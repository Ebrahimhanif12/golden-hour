/* portal.html: the cases, freezes and notices of the officer's own bank. */

const portalUser = requireUser("officer");

const PORTAL_TABS = [
  { id: "cases", label: "Cases" },
  { id: "freezes", label: "Freezes" },
  { id: "notices", label: "Notices" },
];

function portalPage() {
  return {
    ...createTabs(PORTAL_TABS, function () { this.refresh(); }),
    bankName: bankName(portalUser?.bank_id),
    cases: createCaseList(),
    freezes: createResource("/freezes", []),
    notices: createResource("/notices", []),

    // Drafts live outside the loaded data, so a refresh never wipes what someone is typing.
    newNotice: "",
    editing: { id: null, text: "" },
    removingId: null,
    saving: false,

    init() {
      keepFresh(() => this.refresh());
    },

    refresh() {
      this[this.tab].load();
    },

    get sortedFreezes() {
      return [...this.freezes.data].sort((a, b) => String(b.created_at).localeCompare(String(a.created_at)));
    },

    async saveNotices(action, message) {
      this.saving = true;
      const worked = await runAction(action, message);
      if (worked) await this.notices.load();
      this.saving = false;
      return worked;
    },

    async addNotice() {
      const text = this.newNotice.trim();
      if (!text) return;
      if (await this.saveNotices(() => api.post("/notices", { text }), "Notice added.")) {
        this.newNotice = "";
      }
    },

    startEditing(notice) {
      this.editing = { id: notice.id, text: notice.text };
      this.removingId = null;
    },

    stopEditing() {
      this.editing = { id: null, text: "" };
    },

    async replaceNotice() {
      const { id } = this.editing;
      const text = this.editing.text.trim();
      if (!text) return;
      if (await this.saveNotices(() => api.put(`/notices/${encodeURIComponent(id)}`, { text }), "Notice replaced.")) {
        this.stopEditing();
      }
    },

    async removeNotice(id) {
      await this.saveNotices(() => api.delete(`/notices/${encodeURIComponent(id)}`), "Notice removed.");
      this.removingId = null;
    },
  };
}
