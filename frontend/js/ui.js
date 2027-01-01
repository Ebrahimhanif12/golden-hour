/*
 * Shared by all signed-in pages: text formatting, auto-refreshing data,
 * tabs, the top bar and the case table.
 */
const PRODUCT_NAME = "Golden Hour";
const REFRESH_MS = 10000;

const BANK_NAMES = {
  BCB: "Byte City Bank",
  DOEL: "Doel Wallet",
  NEON: "Neon Bank",
  OHB: "Old Harbour Bank",
  SKY: "Skyline Bank",
};

/* ---------- Formatting ---------- */

const bankName = (bankId) => BANK_NAMES[bankId] ?? bankId ?? "Unknown bank";

function formatMoney(amount) {
  if (amount === null || amount === undefined || amount === "") return "None";
  return `Tk ${Number(amount).toLocaleString("en-IN", { maximumFractionDigits: 2 })}`;
}

function formatUsd(amount, digits = 4) {
  return `$${Number(amount ?? 0).toFixed(digits)}`;
}

/**
 * Shows ISO dates in local time. Anything else (such as a city clock "23:10") stays as sent.
 * Byte City's own times end in +06:00. They keep the city's clock in every browser, so they match the texts of a case.
 */
function formatTime(value) {
  if (!value) return "";
  if (/T.*\+06:00$/.test(value)) value = value.slice(0, 19);
  const date = new Date(value);
  const isIsoDate = /^\d{4}-\d{2}-\d{2}/.test(value) && !Number.isNaN(date.getTime());
  if (!isIsoDate) return String(value);
  const day = date.toLocaleDateString("en-GB", { day: "numeric", month: "short" });
  return `${day}, ${date.toLocaleTimeString("en-GB")}`;
}

/** "freeze_request" -> "Freeze request" */
function humanize(value) {
  const text = String(value ?? "").replace(/[_-]+/g, " ").trim();
  return text.charAt(0).toUpperCase() + text.slice(1);
}

const WAITING_WORDS = /\b(pending|wait|await)/i;
const BAD_WORDS = /\b(reject|refus|fail|error|denied|timeout|timed out|suspend|expired)/i;
const GOOD_WORDS = /\b(accept|approv|confirm|active|success|frozen|ok\b|done|released|verified)/i;

/** What each outcome means, for someone who doesn't know the city's words. */
const OUTCOME_MEANING = {
  recovered: "All the stolen money is frozen.",
  partial: "Part of the stolen money is frozen.",
  lost: "None of the stolen money could be saved.",
  rejected: "Not a theft, or not a request to act on.",
  duplicate: "Another case already covers this payment.",
  released: "The freeze was wrong, so it was lifted.",
  release_refused: "The freeze stays.",
};

/** Picks a badge colour for a status or result word that the backend sent. */
function toneClass(value) {
  if (String(value ?? "").startsWith("“")) return ""; // a caller's own words are not a status
  if (WAITING_WORDS.test(value)) return "badge-plain";
  if (BAD_WORDS.test(value)) return "badge-bad";
  if (GOOD_WORDS.test(value)) return "badge-good";
  return "badge-plain";
}

/* ---------- Data that refreshes itself ---------- */

/**
 * Holds the data of one GET endpoint with its loading and error state.
 * If a refresh fails, the old data stays on screen and `error` says why.
 */
function createResource(path, emptyValue) {
  return {
    data: emptyValue,
    loaded: false,
    error: "",
    updatedAt: "",
    lastSent: 0,
    lastShown: 0,

    async load() {
      const ticket = ++this.lastSent;
      let data;
      let message = "";
      try {
        data = await api.get(path);
      } catch (error) {
        message = error.message;
      }
      // A slow older answer must not replace a newer one.
      if (ticket < this.lastShown) return;
      this.lastShown = ticket;

      if (message) {
        // One toast when the trouble starts, not one every 10 seconds.
        if (!this.error) showToast(message);
        this.error = message;
        return;
      }
      this.data = data;
      this.loaded = true;
      this.error = "";
      this.updatedAt = new Date().toLocaleTimeString("en-GB");
    },
  };
}

/** Runs `load` now and then every 10 seconds while the browser tab is visible. */
function keepFresh(load) {
  load();
  setInterval(() => {
    if (!document.hidden) load();
  }, REFRESH_MS);
}

/** Tab state kept in the URL hash, so Back and reload return to the same tab. */
function createTabs(tabs, onChange) {
  const fromHash = () => {
    const id = location.hash.slice(1);
    return tabs.some((tab) => tab.id === id) ? id : tabs[0].id;
  };
  return {
    tabs,
    tab: fromHash(),
    openTab(id) {
      this.tab = id;
      history.replaceState(null, "", `#${id}`);
      onChange.call(this);
    },
  };
}

/* ---------- Cases list (admin and portal) ---------- */

/** Urgent first, then open cases, then the newest change. */
function compareCases(a, b) {
  return (
    Number(b.urgent) - Number(a.urgent) ||
    Number(b.status === "open") - Number(a.status === "open") ||
    String(b.updated_at).localeCompare(String(a.updated_at))
  );
}

function createCaseList() {
  return {
    ...createResource("/cases", []),
    status: "all",
    search: "",

    get visible() {
      const words = this.search.trim().toLowerCase();
      return this.data
        .filter((item) => this.status === "all" || item.status === this.status)
        .filter((item) =>
          [item.case_id, item.run_id, item.title].join(" ").toLowerCase().includes(words)
        )
        .sort(compareCases);
    },
    count(status) {
      return status === "all"
        ? this.data.length
        : this.data.filter((item) => item.status === status).length;
    },
  };
}

/* ---------- Shared HTML ---------- */

/** <refresh-note of="cases">: says how fresh a resource is, or why it could not refresh. */
class RefreshNote extends HTMLElement {
  connectedCallback() {
    const resource = this.getAttribute("of");
    this.innerHTML = `
      <p class="text-sm text-muted" x-show="${resource}.loaded && !${resource}.error">
        Updated <span x-text="${resource}.updatedAt"></span>, refreshes every 10 seconds
      </p>
      <p class="text-sm font-medium text-urgent" x-show="${resource}.loaded && ${resource}.error" role="status">
        Not refreshing: <span x-text="${resource}.error"></span>
        Showing data from <span x-text="${resource}.updatedAt"></span>.
      </p>`;
  }
}

/** <load-state of="cases">: shown until the first successful load. */
class LoadState extends HTMLElement {
  connectedCallback() {
    const resource = this.getAttribute("of");
    this.innerHTML = `
      <div class="empty" x-show="!${resource}.loaded" role="status">
        <p x-show="!${resource}.error">Loading…</p>
        <div x-show="${resource}.error">
          <p class="font-medium text-urgent" x-text="${resource}.error"></p>
          <button type="button" class="btn-quiet mt-3" @click="${resource}.load()">Try again</button>
        </div>
      </div>`;
  }
}

/** <case-table>: needs a `cases` list from createCaseList() in the page's Alpine data. */
class CaseTable extends HTMLElement {
  connectedCallback() {
    this.innerHTML = `
      <div class="mb-3 flex flex-wrap items-center gap-3">
        <div class="flex overflow-hidden rounded-md border border-line bg-white" role="group" aria-label="Filter by status">
          <template x-for="status in ['all', 'open', 'closed']" :key="status">
            <button type="button" class="choice" :class="cases.status === status && 'choice-active'"
              :aria-pressed="cases.status === status" @click="cases.status = status"
              x-text="humanize(status) + ' (' + cases.count(status) + ')'"></button>
          </template>
        </div>
        <input type="search" class="field max-w-64 !py-1.5 !text-sm" x-model="cases.search"
          placeholder="Case, run or title" aria-label="Search cases">
        <refresh-note of="cases" class="sm:ml-auto"></refresh-note>
      </div>

      <div class="panel overflow-x-auto">
        <load-state of="cases"></load-state>
        <p class="empty" x-show="cases.loaded && !cases.visible.length"
          x-text="cases.data.length ? 'No case matches this filter.' : 'No cases yet. They appear here as soon as the system opens one.'"></p>
        <table class="data-table" x-show="cases.visible.length">
          <thead>
            <tr>
              <th>Case</th>
              <th class="max-md:hidden">Banks</th>
              <th class="max-md:hidden text-right">Amount</th>
              <th class="max-md:hidden">Status</th>
              <th class="max-md:hidden">Outcome</th>
              <th class="max-md:hidden">Last change</th>
            </tr>
          </thead>
          <tbody>
            <template x-for="item in cases.visible" :key="item.run_id + item.case_id">
              <tr class="hover:bg-page" :class="item.urgent && 'bg-urgent-tint/40'">
                <td class="md:min-w-64">
                  <div class="flex flex-wrap items-center gap-2">
                    <a class="link" :href="caseUrl(item.case_id)" x-text="item.case_id"></a>
                    <span class="text-muted" x-text="'Run ' + item.run_id"></span>
                    <span class="badge-urgent" x-show="item.urgent">URGENT</span>
                    <span class="badge-unsure" x-show="item.unsure">UNSURE</span>
                  </div>
                  <p class="mt-0.5 text-base" x-text="item.title"></p>
                  <!-- On phones the other columns are hidden, so the key facts go here. -->
                  <div class="mt-1 text-muted md:hidden">
                    <p class="font-medium text-ink" x-text="formatMoney(item.amount) + ', ' + humanize(item.status).toLowerCase()"></p>
                    <p x-text="humanize(item.outcome) || 'Not decided yet'"></p>
                    <p x-text="(item.banks ?? []).join(', ')"></p>
                  </div>
                </td>
                <td class="max-md:hidden" x-text="(item.banks ?? []).join(', ')"></td>
                <td class="max-md:hidden text-right font-medium whitespace-nowrap" x-text="formatMoney(item.amount)"></td>
                <td class="max-md:hidden"><span :class="item.status === 'open' ? 'badge bg-action-tint text-action-dark' : 'badge-plain'" x-text="humanize(item.status)"></span></td>
                <td class="max-md:hidden min-w-40" x-text="humanize(item.outcome) || 'Not decided yet'"></td>
                <td class="max-md:hidden whitespace-nowrap text-muted" x-text="formatTime(item.updated_at)"></td>
              </tr>
            </template>
          </tbody>
        </table>
      </div>`;
  }
}

/** <top-bar>: product name, who is signed in and the logout button. */
class TopBar extends HTMLElement {
  connectedCallback() {
    const user = session.get();
    if (!user) return;
    this.innerHTML = `
      <p class="bg-unsure px-4 py-1 text-center text-sm font-semibold text-unsure-ink" hidden data-mock>
        Mock mode: everything on this page is made-up test data
      </p>
      <header class="bg-navy text-white">
        <div class="mx-auto flex max-w-7xl flex-wrap items-center justify-between gap-x-6 gap-y-2 px-4 py-3 sm:px-6">
          <a class="text-xl font-bold" data-home></a>
          <div class="flex items-center gap-4 text-sm">
            <p><span class="font-semibold" data-name></span><span class="block text-white/75" data-place></span></p>
            <button type="button" class="btn border-white/30 text-white hover:bg-navy-soft" data-logout>Log out</button>
          </div>
        </div>
      </header>`;
    const part = (name) => this.querySelector(`[data-${name}]`);
    part("mock").hidden = !MOCK_MODE;
    part("home").textContent = PRODUCT_NAME;
    part("home").href = session.homePage(user);
    part("name").textContent = user.name;
    part("place").textContent = user.role === "admin" ? "Administrator" : bankName(user.bank_id);
    part("logout").onclick = logout;
  }
}

customElements.define("refresh-note", RefreshNote);
customElements.define("load-state", LoadState);
customElements.define("case-table", CaseTable);
customElements.define("top-bar", TopBar);
