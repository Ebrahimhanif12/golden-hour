/* admin.html: banks and officers, activity, LLM cost and all cases. */

requireUser("admin");

const ADMIN_TABS = [
  { id: "banks", label: "Banks" },
  { id: "activity", label: "Activity" },
  { id: "costs", label: "LLM cost" },
  { id: "cases", label: "All cases" },
];

const OFFICER_ORDER = ["pending", "approved", "suspended"];

function adminPage() {
  return {
    ...createTabs(ADMIN_TABS, function () { this.refresh(); }),
    banks: createResource("/admin/banks", []),
    activity: createResource("/admin/activity", []),
    costs: createResource("/admin/costs", { total_usd: 0, cases: [] }),
    cases: createCaseList(),
    activityBank: "",
    failuresOnly: false,
    acting: false,

    init() {
      keepFresh(() => this.refresh());
    },

    /** Loads the open tab. The banks are always loaded, for the "waiting" count on their tab. */
    refresh() {
      this.banks.load();
      if (this.tab !== "banks") this[this.tab].load();
    },

    get pendingCount() {
      return this.banks.data.flatMap((bank) => bank.officers)
        .filter((officer) => officer.status === "pending").length;
    },

    sortedOfficers(bank) {
      return [...bank.officers].sort(
        (a, b) => OFFICER_ORDER.indexOf(a.status) - OFFICER_ORDER.indexOf(b.status)
      );
    },

    get visibleActivity() {
      return this.activity.data
        .filter((item) => !this.activityBank || item.bank_id === this.activityBank)
        .filter((item) => !this.failuresOnly || !item.ok)
        .sort((a, b) => String(b.time).localeCompare(String(a.time)));
    },

    get failureCount() {
      return this.activity.data.filter((item) => !item.ok).length;
    },

    /** Everything we paid for, also work that belongs to no case, such as reading the bank documents. */
    get totalCost() {
      return this.costs.data.total_usd + (this.costs.data.other_usd ?? 0);
    },

    get costsByAmount() {
      return [...this.costs.data.cases].sort((a, b) => b.cost_usd - a.cost_usd);
    },

    async act(path, message) {
      this.acting = true;
      await runAction(() => api.post(path), message);
      await this.banks.load();
      this.acting = false;
    },
    approveOfficer(officer) {
      return this.act(`/admin/officers/${encodeURIComponent(officer.id)}/approve`, `${officer.name} can now sign in.`);
    },
    suspendOfficer(officer) {
      if (!confirm(`Suspend ${officer.name}? They lose access at once.`)) return;
      return this.act(`/admin/officers/${encodeURIComponent(officer.id)}/suspend`, `${officer.name} is suspended.`);
    },
    suspendBank(bank) {
      if (!confirm(`Suspend ${bank.name}? All its officers lose access at once. The AI keeps working on its cases.`)) return;
      return this.act(`/admin/banks/${bank.bank_id}/suspend`, `The portal of ${bank.name} is closed.`);
    },
    activateBank(bank) {
      return this.act(`/admin/banks/${bank.bank_id}/activate`, `The portal of ${bank.name} is open.`);
    },
  };
}
