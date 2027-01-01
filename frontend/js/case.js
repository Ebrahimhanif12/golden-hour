/* case.html?id=...: one case, from the first message to the final report. */

const caseUser = requireUser("admin", "officer");
const CASE_ID = new URLSearchParams(location.search).get("id") ?? "";

const DECISION_KINDS = ["verdict", "release_verdict", "decision"];

function casePage() {
  return {
    caseId: CASE_ID,
    record: createResource(`/cases/${encodeURIComponent(CASE_ID)}`, null),
    homeUrl: caseUser ? session.homePage(caseUser) + "#cases" : "",
    canCorrect: caseUser?.role === "officer",
    drawnTrail: "",
    whyOpen: false,

    // The open "mark as wrong" form. Kept outside the record, so a refresh never wipes it.
    correction: { stepId: null, note: "" },
    saving: false,

    init() {
      document.title = `${CASE_ID} | ${PRODUCT_NAME}`;
      keepFresh(() => this.refresh());
    },

    /** The case itself. Never null inside the template, which only shows after loading. */
    get item() {
      return this.record.data ?? {};
    },

    async refresh() {
      await this.record.load();
      this.$nextTick(() => this.drawMap());
    },

    /** Redraws only when the trail changed, so a refresh does not reset the scroll position. */
    drawMap() {
      const trail = this.item.money_trail ?? [];
      const version = JSON.stringify(trail);
      if (!trail.length || version === this.drawnTrail) return;
      drawMoneyMap(this.$refs.map, JSON.parse(version), caseUser.bank_id);
      this.drawnTrail = version;
    },

    get frozenTotal() {
      return (this.item.money_trail ?? []).reduce((sum, { frozen_amount }) => sum + Number(frozen_amount ?? 0), 0);
    },

    /** The newest judgement: it says in one place why the case went the way it did. */
    get decision() {
      return (this.item.steps ?? []).findLast((step) => DECISION_KINDS.includes(step.kind) && step.reason);
    },

    get unsureSteps() {
      return (this.item.steps ?? []).filter((step) => step.uncertainty);
    },

    /** Corrections that the server links to this step through an optional step_id. */
    correctionsOf(step) {
      return (this.item.corrections ?? []).filter((correction) => correction.step_id === step.id);
    },

    openCorrection(step) {
      this.correction = { stepId: step.id, note: "" };
    },

    closeCorrection() {
      this.correction = { stepId: null, note: "" };
    },

    async saveCorrection() {
      const body = { step_id: this.correction.stepId, note: this.correction.note.trim() };
      if (!body.note) return;
      this.saving = true;
      const path = `/cases/${encodeURIComponent(CASE_ID)}/corrections`;
      if (await runAction(() => api.post(path, body), "Correction saved.")) {
        this.closeCorrection();
        await this.refresh();
      }
      this.saving = false;
    },
  };
}
