/*
 * MOCK MODE (?mock=1): a small fake backend that answers every endpoint of the
 * API contract, so the front end can be built and tested without the server.
 * All people, accounts and amounts are invented. Changes last until the browser
 * tab is closed. api.js loads this file only in mock mode.
 */
const MOCK_DB_KEY = "goldenhour.mock.db";
const MOCK_DELAY_MS = 250;
const MOCK_PASSWORD = "demo1234";

/* ---------- Test data ---------- */

const mockStart = Date.now() - 75 * 60 * 1000;
/** The ISO time `minute` minutes after the mock run started. */
const at = (minute) => new Date(mockStart + minute * 60 * 1000).toISOString();

const transfer = (tx, minute, from, to, amount, frozen = 0) => ({
  tx, at: at(minute),
  from_account: from, from_bank: mockBankOf(from),
  to_account: to, to_bank: mockBankOf(to),
  amount, frozen_amount: frozen,
});

function mockBankOf(account) {
  return { BC: "BCB", DW: "DOEL", NB: "NEON", OH: "OHB", SK: "SKY" }[account.slice(0, 2)];
}

const step = (id, minute, kind, summary, result, reason, extra = {}) => ({
  id, time: at(minute), kind, summary, result, reason,
  documents: [], evidence: [], uncertainty: null, ...extra,
});

const MOCK_CASES = [
  {
    case_id: "C-1041", run_id: "R-7", status: "open", urgent: true, unsure: true,
    title: "Account emptied after a fake support call",
    outcome: "Most of the money frozen, one freeze rejected",
    amount: 92000, banks: ["BCB", "DOEL", "NEON", "SKY"], cost_usd: 0.0412, updated_at: at(71),
    caller_message:
      "আপনার ৯২,০০০ টাকার মধ্যে ৮০,৫০০ টাকা আটকে রাখা হয়েছে। বাকি ১১,৫০০ টাকার খোঁজ চলছে। টাকা ফেরত দেওয়ার কাজ আপনার ব্যাংক করবে। কাউকে আপনার পিন বা ওটিপি দেবেন না।",
    bank_report:
      "Customer of BC-20417 was tricked into sharing a one-time code. Two transfers left within three minutes, to DW-55310 and NB-30982. We froze Tk 42,000 at Neon Bank and Tk 38,500 at Doel Wallet. Tk 11,500 reached SK-11876. Skyline Bank rejected that freeze because its rule asks for a police report.",
    linked_case_ids: ["C-1038"],
    money_trail: [
      transfer("TX-88101", 52, "BC-20417", "DW-55310", 50000, 20000),
      transfer("TX-88104", 54, "BC-20417", "NB-30982", 42000, 42000),
      transfer("TX-88117", 58, "DW-55310", "DW-71204", 30000, 18500),
      transfer("TX-88129", 63, "DW-71204", "SK-11876", 11500, 0),
    ],
    steps: [
      step("S-1", 57, "message", "Caller reported money leaving the account after a phone call",
        "Theft report understood", "The message is in Bangla and describes a caller who asked for a one-time code. This matches a theft by trick, not a payment dispute.",
        { evidence: ["MSG-3301"] }),
      step("S-2", 57.5, "look_up", "Looked up the last transfers of BC-20417",
        "Two transfers match the story", "Both left within three minutes, to accounts this customer never paid before. Together they make the Tk 92,000 the caller named.",
        { evidence: ["TX-88101", "TX-88104"] }),
      step("S-3", 58.5, "freeze", "Asked Neon Bank to freeze Tk 42,000 in NB-30982",
        "Accepted", "The full amount was still in the account. The Neon Bank rule allows a temporary freeze with the transfer id and the caller's report.",
        { documents: ["NEON-CIR-14"], evidence: ["TX-88104", "MSG-3301"] }),
      step("S-4", 59, "linked_case", "Found DW-55310 in an earlier case",
        "Linked to C-1038", "Another victim's money went to the same account 40 minutes earlier. Two unrelated victims make an innocent explanation unlikely.",
        { evidence: ["TX-87902", "TX-88101"] }),
      step("S-5", 60, "freeze", "Asked Doel Wallet to freeze Tk 20,000 in DW-55310 and Tk 18,500 in DW-71204",
        "Accepted", "Only the stolen part was frozen. DW-71204 also holds Tk 3,200 from before the theft, which stays free.",
        { documents: ["DOEL-MAN-03"], evidence: ["TX-88101", "TX-88117"],
          uncertainty: "DW-71204 is used for ordinary payments too. Its owner may not know that the money was stolen." }),
      step("S-6", 66, "freeze", "Asked Skyline Bank to freeze Tk 11,500 in SK-11876",
        "Rejected: EVIDENCE_MISSING", "Skyline Bank accepts a freeze only with a police report when the victim is at another bank.",
        { documents: ["SKY-CIR-22"], evidence: ["TX-88129"] }),
      step("S-7", 67, "ask_caller", "Asked the caller for POLICE_REPORT",
        "Waiting for an answer", "With the report, the freeze can be sent again under the same rule.",
        { documents: ["SKY-CIR-22"],
          uncertainty: "The money may leave SK-11876 before the report arrives." }),
    ],
    corrections: [],
  },
  {
    case_id: "C-1044", run_id: "R-7", status: "open", urgent: true, unsure: false,
    title: "Large transfer the customer did not make",
    outcome: "Frozen for now, large freeze needs approval",
    amount: 150000, banks: ["OHB", "NEON", "BCB"], cost_usd: 0.0287, updated_at: at(73),
    caller_message: "We have temporarily frozen Tk 1,50,000 that left your account. The banks are now checking it. We will write again when the freeze is confirmed.",
    bank_report: "OH-58803 was used from a new device at night. Tk 1,50,000 went to NB-30415, and Tk 60,000 of it moved on to BC-47190. Both parts are under a temporary freeze. Neon Bank must approve its freeze because it is above Tk 75,000.",
    linked_case_ids: [],
    money_trail: [
      transfer("TX-88140", 61, "OH-58803", "NB-30415", 150000, 90000),
      transfer("TX-88151", 65, "NB-30415", "BC-47190", 60000, 60000),
    ],
    steps: [
      step("S-1", 66, "message", "Caller wrote that Tk 1,50,000 left without permission",
        "Theft report understood", "The customer names the amount and time, and says the phone was stolen an hour before.", { evidence: ["MSG-3318"] }),
      step("S-2", 66.5, "one_time_code", "Sent a one-time code to the phone registered on OH-58803",
        "Confirmed", "The phone was replaced with the same number, so the owner could answer.", { evidence: ["ANS-0771"] }),
      step("S-3", 68, "freeze", "Asked Neon Bank and Byte City Bank for temporary freezes",
        "Accepted", "Both rules allow a temporary freeze on a confirmed report from the account owner.",
        { documents: ["NEON-CIR-14", "BCB-MAN-07"], evidence: ["TX-88140", "TX-88151", "ANS-0771"] }),
      step("S-4", 73, "approval", "Asked Neon Bank to approve the Tk 90,000 freeze",
        "Waiting for approval", "Neon Bank asks for approval above Tk 75,000.", { documents: ["NEON-CIR-19"], evidence: ["TX-88140"] }),
    ],
    corrections: [],
  },
  {
    case_id: "C-1043", run_id: "R-7", status: "closed", urgent: false, unsure: true,
    title: "Request to freeze a shop after a phone purchase",
    outcome: "Refused, not a theft",
    amount: 6500, banks: ["NEON", "BCB"], cost_usd: 0.0193, updated_at: at(64),
    caller_message: "Apnar payment ta ekta dokaner kena-kata, churi na. Tai taka freeze kora jabe na. Phone niye somossa thakle dokaner sathe kotha bolun.",
    bank_report: "The caller said that Tk 6,500 was stolen. The records show a payment with the note \"phone cover and charger\" to a shop that the caller had paid twice before. We did not freeze the shop's account.",
    linked_case_ids: [],
    money_trail: [transfer("TX-87990", 21, "NB-41877", "BC-33056", 6500, 0)],
    steps: [
      step("S-1", 55, "message", "Caller asked to freeze BC-33056 for stealing Tk 6,500",
        "Claim noted, not yet believed", "A caller's words are a claim. The records must support it.", { evidence: ["MSG-3290"] }),
      step("S-2", 56, "look_up", "Looked up earlier transfers between NB-41877 and BC-33056",
        "Two earlier payments found", "An officer's correction in C-0987 says to check the payment history first. The caller paid the same shop twice in the last month, each time with a shopping note.", { evidence: ["TX-85210", "TX-86644", "TX-87990"] }),
      step("S-3", 57, "ask_caller", "Asked the caller for HOW_IT_HAPPENED",
        "Answer received", "The answer says that the phone cover was the wrong colour.", { evidence: ["ANS-0764"] }),
      step("S-4", 58, "decision", "Decided not to freeze the shop",
        "Refused", "This is a quarrel over goods. A freeze would stop an innocent shop from paying its supplier.",
        { documents: ["BCB-MAN-07"], evidence: ["TX-87990", "ANS-0764"],
          uncertainty: "The caller changed the story once. We are fairly sure, but not certain, that no one else used the account." }),
    ],
    corrections: [],
  },
  {
    case_id: "C-1040", run_id: "R-7", status: "closed", urgent: false, unsure: false,
    title: "Stolen savings moved to another bank",
    outcome: "All money frozen",
    amount: 38000, banks: ["SKY", "OHB"], cost_usd: 0.0226, updated_at: at(49),
    caller_message: "All Tk 38,000 that was taken from your account is now frozen at Old Harbour Bank. Skyline Bank will contact you about getting it back.",
    bank_report: "Tk 38,000 left SK-20744 through a link in a fake prize message. All of it was still in OH-61529. The first freeze was rejected because a police report was missing. The caller sent it, and the second request was accepted and confirmed.",
    linked_case_ids: [],
    money_trail: [transfer("TX-87931", 24, "SK-20744", "OH-61529", 38000, 38000)],
    steps: [
      step("S-1", 29, "message", "Caller wrote about a fake prize link", "Theft report understood", "The caller followed a link and entered a PIN.", { evidence: ["MSG-3247"] }),
      step("S-2", 30, "freeze", "Asked Old Harbour Bank to freeze Tk 38,000", "Rejected: EVIDENCE_MISSING", "The request did not include a police report.", { documents: ["OHB-MAN-11"], evidence: ["TX-87931"] }),
      step("S-3", 31, "ask_caller", "Asked the caller for POLICE_REPORT", "File received", "The scanned report names the same amount and time as the bank records.", { evidence: ["FILE-0112"] }),
      step("S-4", 37, "freeze", "Sent the freeze request again with the police report", "Accepted", "The rule was met this time.", { documents: ["OHB-MAN-11"], evidence: ["TX-87931", "FILE-0112"] }),
      step("S-5", 48, "confirm_freeze", "Confirmed the temporary freeze", "Confirmed", "No new facts spoke against it.", { documents: ["OHB-MAN-11"], evidence: ["FZ-496"] }),
    ],
    corrections: [],
  },
  {
    case_id: "C-1038", run_id: "R-7", status: "closed", urgent: false, unsure: false,
    title: "Money sent to a fake job agent",
    outcome: "Money gone before the report",
    amount: 15000, banks: ["OHB", "DOEL"], cost_usd: 0.0158, updated_at: at(41),
    caller_message: "The Tk 15,000 you sent was taken out as cash before you wrote to us, so we could not freeze it. Please file a police report. Your bank has all the details.",
    bank_report: "OH-64120 paid Tk 15,000 to DW-55310 for a job that does not exist. The money was withdrawn nine minutes later. The caller wrote 20 minutes after the transfer.",
    linked_case_ids: ["C-1041"],
    money_trail: [transfer("TX-87902", 12, "OH-64120", "DW-55310", 15000, 0)],
    steps: [
      step("S-1", 32, "message", "Caller reported paying a fake job agent", "Theft report understood", "The caller was tricked into sending the money.", { evidence: ["MSG-3251"] }),
      step("S-2", 33, "look_up", "Looked up DW-55310", "Nothing left to freeze", "The balance is Tk 0. The full amount was withdrawn as cash.", { evidence: ["TX-87902"] }),
      step("S-3", 34, "watch", "Started watching DW-55310", "Accepted", "A new transfer to this account would probably be stolen money as well.", { evidence: ["TX-87902"] }),
    ],
    corrections: [],
  },
  {
    case_id: "C-0987", run_id: "R-6", status: "closed", urgent: false, unsure: false,
    title: "Shop owner asked for frozen money back",
    outcome: "Released, frozen by mistake",
    amount: 24000, banks: ["DOEL", "SKY"], cost_usd: 0.0174, updated_at: at(-180),
    caller_message: "Your Tk 24,000 is free again. It was frozen by mistake. We are sorry for the trouble this caused your shop.",
    bank_report: "SK-20933 received Tk 24,000 for a rice delivery. The receipt matches the amount, date and sender, so the freeze was released.",
    linked_case_ids: [],
    money_trail: [transfer("TX-80415", -300, "DW-48002", "SK-20933", 24000, 0)],
    steps: [
      step("S-1", -210, "message", "Shop owner asked why Tk 24,000 is frozen", "Release request understood", "The caller is signed in as the owner of SK-20933.", { evidence: ["MSG-2904"] }),
      step("S-2", -205, "ask_caller", "Asked the caller for a receipt", "File received", "The receipt shows a rice delivery on the same day and for the same amount.", { evidence: ["FILE-0098", "TX-80415"] }),
      step("S-3", -190, "release", "Asked Skyline Bank to release the freeze", "Released", "The sender has made the same kind of payment every month.", { documents: ["SKY-CIR-09"], evidence: ["FILE-0098"] }),
    ],
    corrections: [
      { time: at(-170), officer: "Tanvir Hasan", step_id: "S-2", note: "The regular monthly payments were enough here. Check the payment history before asking a shop for a receipt." },
    ],
  },
];

const freeze = (id, caseId, account, amount, kind, status, documentId, minute) => ({
  freeze_id: id, case_id: caseId, bank_id: mockBankOf(account), account_id: account,
  amount, kind, status, document_id: documentId, created_at: at(minute),
});

const MOCK_FREEZES = [
  freeze("FZ-509", "C-1044", "NB-30415", 90000, "temporary", "waiting_for_approval", "NEON-CIR-19", 68),
  freeze("FZ-508", "C-1044", "BC-47190", 60000, "temporary", "active", "BCB-MAN-07", 68),
  freeze("FZ-505", "C-1041", "SK-11876", 11500, "temporary", "rejected", "SKY-CIR-22", 66),
  freeze("FZ-503", "C-1041", "DW-71204", 18500, "temporary", "active", "DOEL-MAN-03", 60),
  freeze("FZ-502", "C-1041", "DW-55310", 20000, "temporary", "active", "DOEL-MAN-03", 60),
  freeze("FZ-501", "C-1041", "NB-30982", 42000, "temporary", "active", "NEON-CIR-14", 58.5),
  freeze("FZ-496", "C-1040", "OH-61529", 38000, "confirmed", "active", "OHB-MAN-11", 37),
  freeze("FZ-452", "C-0987", "SK-20933", 24000, "temporary", "released", "SKY-CIR-09", -290),
];

const activity = (minute, bankId, kind, ok, detail, runId = "R-7") => ({
  time: at(minute), run_id: runId, bank_id: bankId, kind, ok, detail,
});

const MOCK_ACTIVITY = [
  activity(73, "NEON", "approval", true, "Asked for approval of FZ-509"),
  activity(68, "BCB", "freeze", true, "FZ-508 accepted for Tk 60,000"),
  activity(68, "NEON", "freeze", true, "FZ-509 accepted for Tk 90,000"),
  activity(66, "SKY", "freeze", false, "FZ-505 rejected: EVIDENCE_MISSING"),
  activity(62, "DOEL", "look_up", false, "No answer in 5 seconds, tried again and it worked"),
  activity(60, "DOEL", "freeze", true, "FZ-502 and FZ-503 accepted"),
  activity(58.5, "NEON", "freeze", true, "FZ-501 accepted for Tk 42,000"),
  activity(48, "OHB", "confirm_freeze", true, "FZ-496 confirmed"),
  activity(40, "NEON", "rule_change", true, "New document NEON-CIR-19 replaces NEON-CIR-12"),
  activity(37, "OHB", "freeze", true, "FZ-496 accepted for Tk 38,000"),
  activity(30, "OHB", "freeze", false, "Freeze rejected: EVIDENCE_MISSING"),
  activity(1, "SKY", "connect", false, "No token from this bank, only basic facts available"),
  activity(0, "BCB", "connect", true, "Bank connected"),
  activity(-190, "SKY", "release", true, "FZ-452 released", "R-6"),
];

const officer = (id, bankId, name, email, status) => ({ id, bank_id: bankId, name, email, status });

const createMockDb = () => ({
  cases: MOCK_CASES,
  freezes: MOCK_FREEZES,
  activity: MOCK_ACTIVITY,
  banks: [
    { bank_id: "BCB", name: "Byte City Bank", status: "active", connected: true },
    { bank_id: "DOEL", name: "Doel Wallet", status: "active", connected: true },
    { bank_id: "NEON", name: "Neon Bank", status: "active", connected: true },
    { bank_id: "OHB", name: "Old Harbour Bank", status: "active", connected: true },
    { bank_id: "SKY", name: "Skyline Bank", status: "active", connected: false },
  ],
  officers: [
    officer("O-1", "BCB", "Nusrat Jahan", "officer@bcb.test", "approved"),
    officer("O-2", "NEON", "Tanvir Hasan", "officer@neon.test", "approved"),
    officer("O-3", "DOEL", "Farhana Islam", "officer@doel.test", "approved"),
    officer("O-4", "DOEL", "Imran Kabir", "imran@doel.test", "pending"),
    officer("O-5", "OHB", "Sadia Rahman", "sadia@ohb.test", "pending"),
    officer("O-6", "BCB", "Mahmud Alam", "mahmud@bcb.test", "suspended"),
  ],
  notices: [
    { id: "N-1", bank_id: "NEON", text: "On Thursday our branches close at 2 PM.", updated_at: at(-1500) },
    { id: "N-2", bank_id: "NEON", text: "নতুন এটিএম কার্ড পেতে এখন ৩ কর্মদিবস লাগে।", updated_at: at(-400) },
    { id: "N-3", bank_id: "BCB", text: "The Station Road branch is closed for repairs until 10 January.", updated_at: at(-900) },
  ],
});

/* ---------- Storage ---------- */

function loadMockDb() {
  const saved = sessionStorage.getItem(MOCK_DB_KEY);
  return saved ? JSON.parse(saved) : createMockDb();
}

const mockDb = loadMockDb();
const saveMockDb = () => sessionStorage.setItem(MOCK_DB_KEY, JSON.stringify(mockDb));
saveMockDb();

/* ---------- Access rules ---------- */

class MockError extends Error {
  constructor(status, detail) {
    super(detail);
    this.status = status;
  }
}

const findOr404 = (list, key, value) => {
  const found = list.find((item) => String(item[key]) === String(value));
  if (!found) throw new MockError(404, "This record was not found.");
  return found;
};

/** Throws unless the officer is approved and the bank is active. */
function checkOfficer(account) {
  if (account.status === "pending") throw new MockError(403, "Your account is waiting for admin approval.");
  if (account.status === "suspended") throw new MockError(403, "Your account is suspended.");
  const bank = findOr404(mockDb.banks, "bank_id", account.bank_id);
  if (bank.status === "suspended") throw new MockError(403, "The portal of your bank is suspended.");
}

/** The mock token is "admin" or the officer's id. */
function mockUser(token) {
  if (token === "admin") return { role: "admin", name: "Admin", bank_id: null };
  const account = mockDb.officers.find((item) => item.id === token);
  if (!account) throw new MockError(401, "Your session has ended. Sign in again.");
  checkOfficer(account);
  return { ...account, role: "officer" };
}

const canSee = (user, item) => user.role === "admin" || item.banks.includes(user.bank_id);

function onlyAdmin(user) {
  if (user.role !== "admin") throw new MockError(403, "Only the administrator can do this.");
}

function ownNotice(user, id) {
  const notice = findOr404(mockDb.notices, "id", id);
  if (notice.bank_id !== user.bank_id) throw new MockError(404, "This record was not found.");
  return notice;
}

function visibleCase(user, caseId) {
  const found = findOr404(mockDb.cases, "case_id", caseId);
  if (!canSee(user, found)) throw new MockError(403, "This case does not involve your bank.");
  return found;
}

const caseSummary = ({ case_id, run_id, title, banks, status, outcome, urgent, unsure, amount, updated_at }) =>
  ({ case_id, run_id, title, banks, status, outcome, urgent, unsure, amount, updated_at });

/* ---------- Endpoints: [method, path, handler({user, id, body})] ---------- */

const PUBLIC_ROUTES = [
  ["POST", /^\/auth\/login$/, ({ body }) => {
    const account = mockDb.officers.find((item) => item.email === body.email);
    const known = body.email === "admin@goldenhour.test" || account;
    if (!known || body.password !== MOCK_PASSWORD) throw new MockError(401, "Wrong email or password.");
    if (!account) return { token: "admin", role: "admin", bank_id: null, name: "Admin" };
    checkOfficer(account);
    return { token: account.id, role: "officer", bank_id: account.bank_id, name: account.name };
  }],
  ["POST", /^\/auth\/signup$/, ({ body }) => {
    if (mockDb.officers.some((item) => item.email === body.email)) {
      throw new MockError(409, "An account with this email already exists.");
    }
    mockDb.officers.push(officer(`O-${Date.now()}`, body.bank_id, body.name, body.email, "pending"));
    return { status: "pending" };
  }],
];

const PRIVATE_ROUTES = [
  ["GET", /^\/admin\/banks$/, ({ user }) => {
    onlyAdmin(user);
    return mockDb.banks.map((bank) => ({
      ...bank,
      officers: mockDb.officers.filter((item) => item.bank_id === bank.bank_id),
    }));
  }],
  ["POST", /^\/admin\/officers\/([^/]+)\/approve$/, ({ user, id }) => {
    onlyAdmin(user);
    findOr404(mockDb.officers, "id", id).status = "approved";
    return { status: "approved" };
  }],
  ["POST", /^\/admin\/officers\/([^/]+)\/suspend$/, ({ user, id }) => {
    onlyAdmin(user);
    findOr404(mockDb.officers, "id", id).status = "suspended";
    return { status: "suspended" };
  }],
  ["POST", /^\/admin\/banks\/([^/]+)\/suspend$/, ({ user, id }) => {
    onlyAdmin(user);
    findOr404(mockDb.banks, "bank_id", id).status = "suspended";
    return { status: "suspended" };
  }],
  ["POST", /^\/admin\/banks\/([^/]+)\/activate$/, ({ user, id }) => {
    onlyAdmin(user);
    findOr404(mockDb.banks, "bank_id", id).status = "active";
    return { status: "active" };
  }],
  ["GET", /^\/admin\/activity$/, ({ user }) => {
    onlyAdmin(user);
    return mockDb.activity;
  }],
  ["GET", /^\/admin\/costs$/, ({ user }) => {
    onlyAdmin(user);
    const cases = mockDb.cases.map(({ case_id, run_id, cost_usd }) => ({ case_id, run_id, cost_usd }));
    return { total_usd: cases.reduce((sum, item) => sum + item.cost_usd, 0), cases };
  }],
  ["GET", /^\/cases$/, ({ user }) =>
    mockDb.cases.filter((item) => canSee(user, item)).map(caseSummary)],
  ["GET", /^\/cases\/([^/]+)$/, ({ user, id }) => {
    const found = visibleCase(user, id);
    const isVisible = (caseId) => canSee(user, findOr404(mockDb.cases, "case_id", caseId));
    return { ...found, linked_case_ids: found.linked_case_ids.filter(isVisible) };
  }],
  ["POST", /^\/cases\/([^/]+)\/corrections$/, ({ user, id, body }) => {
    visibleCase(user, id).corrections.push({
      time: new Date().toISOString(), officer: user.name, step_id: body.step_id, note: body.note,
    });
    return { status: "saved" };
  }],
  ["GET", /^\/freezes$/, ({ user }) =>
    mockDb.freezes.filter((item) => user.role === "admin" || item.bank_id === user.bank_id)],
  ["GET", /^\/notices$/, ({ user }) =>
    mockDb.notices.filter((item) => item.bank_id === user.bank_id)],
  ["POST", /^\/notices$/, ({ user, body }) => {
    const notice = { id: `N-${Date.now()}`, bank_id: user.bank_id, text: body.text, updated_at: new Date().toISOString() };
    mockDb.notices.unshift(notice);
    return notice;
  }],
  ["PUT", /^\/notices\/([^/]+)$/, ({ user, id, body }) =>
    Object.assign(ownNotice(user, id), { text: body.text, updated_at: new Date().toISOString() })],
  ["DELETE", /^\/notices\/([^/]+)$/, ({ user, id }) => {
    mockDb.notices.splice(mockDb.notices.indexOf(ownNotice(user, id)), 1);
    return { status: "removed" };
  }],
];

function runRoute(routes, method, path, context) {
  for (const [routeMethod, pattern, handler] of routes) {
    const match = routeMethod === method && path.match(pattern);
    if (match) {
      const id = match[1] && decodeURIComponent(match[1]);
      return { handled: true, data: handler({ ...context, id }) };
    }
  }
  return { handled: false };
}

/** Answers like the server would: {status, data}. Called by api.js. */
async function mockRequest(method, path, body, token) {
  await new Promise((resolve) => setTimeout(resolve, MOCK_DELAY_MS));
  try {
    let answer = runRoute(PUBLIC_ROUTES, method, path, { body });
    if (!answer.handled) {
      answer = runRoute(PRIVATE_ROUTES, method, path, { body, user: mockUser(token) });
    }
    if (!answer.handled) throw new MockError(404, `The mock has no endpoint ${method} ${path}.`);
    saveMockDb();
    return { status: 200, data: structuredClone(answer.data) };
  } catch (error) {
    if (!(error instanceof MockError)) throw error;
    return { status: error.status, data: { detail: error.message } };
  }
}
