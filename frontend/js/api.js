/*
 * Everything that talks to the backend: session, requests and error toasts.
 * With ?mock=1 in the URL, requests go to mock.js instead of the server.
 */
const API_BASE = "/api";
const REQUEST_TIMEOUT_MS = 15000;
const TOAST_LIFETIME_MS = 6000;

const MOCK_MODE = new URLSearchParams(location.search).get("mock") === "1";
// Separate keys, so a mock login can never be sent to the real backend.
const SESSION_KEY = MOCK_MODE ? "goldenhour.mock.session" : "goldenhour.session";

/* ---------- Page links ---------- */

/** Builds a link to one of our pages and keeps ?mock=1 while it is on. */
function pageUrl(page, params = {}) {
  const query = new URLSearchParams(params);
  if (MOCK_MODE) query.set("mock", "1");
  const text = query.toString();
  return text ? `${page}?${text}` : page;
}

const caseUrl = (caseId) => pageUrl("case.html", { id: caseId });

/* ---------- Session ---------- */

const session = {
  /** @returns {{token, role, bank_id, name} | null} */
  get() {
    try {
      return JSON.parse(localStorage.getItem(SESSION_KEY));
    } catch {
      return null;
    }
  },
  save(user) {
    localStorage.setItem(SESSION_KEY, JSON.stringify(user));
  },
  clear() {
    localStorage.removeItem(SESSION_KEY);
  },
  homePage(user) {
    return pageUrl(user.role === "admin" ? "admin.html" : "portal.html");
  },
};

/**
 * Call first on every private page. Sends visitors who may not be here
 * somewhere else and returns null; otherwise returns the signed-in user.
 * This is only for convenience: the server decides who may read what.
 */
function requireUser(...allowedRoles) {
  const user = session.get();
  if (!user) {
    location.replace(pageUrl("index.html"));
    return null;
  }
  if (!allowedRoles.includes(user.role)) {
    location.replace(session.homePage(user));
    return null;
  }
  return user;
}

function logout() {
  session.clear();
  location.replace(pageUrl("index.html"));
}

/* ---------- Requests ---------- */

class ApiError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

const STATUS_MESSAGES = {
  401: "Your session has ended. Sign in again.",
  403: "You do not have access to this.",
  404: "This record was not found.",
  409: "This was already changed. Reload the page and try again.",
  422: "Some of the information is missing or not valid.",
};

/** Turns a FastAPI error body ({detail: "text"} or {detail: [{loc, msg}]}) into one sentence. */
function errorMessage(status, body) {
  const detail = body?.detail;
  if (typeof detail === "string" && detail) return detail;
  if (Array.isArray(detail) && detail.length) {
    return detail.map((item) => `${item.loc?.at(-1) ?? "input"}: ${item.msg}`).join(". ");
  }
  if (status >= 500) return "The server had a problem. Try again in a moment.";
  return STATUS_MESSAGES[status] ?? `The request failed (${status}).`;
}

async function serverRequest(method, path, body) {
  const headers = { Accept: "application/json" };
  const token = session.get()?.token;
  if (token) headers.Authorization = `Bearer ${token}`;
  if (body !== undefined) headers["Content-Type"] = "application/json";

  let response;
  try {
    response = await fetch(API_BASE + path, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
    });
  } catch {
    throw new ApiError(0, "The server cannot be reached. Check your connection.");
  }
  // 204 responses and proxy error pages have no JSON body.
  const data = await response.json().catch(() => null);
  return { status: response.status, data };
}

let mockLoading = null;

/** mock.js is downloaded only in mock mode, so real users never load fake data. */
function loadMock() {
  mockLoading ??= new Promise((resolve, reject) => {
    const script = document.createElement("script");
    script.src = "js/mock.js";
    script.onload = resolve;
    script.onerror = () => reject(new ApiError(0, "js/mock.js could not be loaded."));
    document.head.append(script);
  });
  return mockLoading;
}

async function mockRequestWhenReady(method, path, body) {
  await loadMock();
  return mockRequest(method, path, body, session.get()?.token);
}

async function request(method, path, body) {
  const send = MOCK_MODE ? mockRequestWhenReady : serverRequest;
  const { status, data } = await send(method, path, body);
  if (status >= 200 && status < 300) return data;

  // A 401 while signing in means a wrong password, not an ended session.
  if (status === 401 && !path.startsWith("/auth/")) {
    session.clear();
    location.replace(pageUrl("index.html", { expired: "1" }));
  }
  throw new ApiError(status, errorMessage(status, data));
}

const api = {
  get: (path) => request("GET", path),
  post: (path, body) => request("POST", path, body),
  put: (path, body) => request("PUT", path, body),
  delete: (path) => request("DELETE", path),
};

/* ---------- Toasts ---------- */

function toastArea() {
  let area = document.getElementById("toasts");
  if (!area) {
    area = document.createElement("div");
    area.id = "toasts";
    area.setAttribute("aria-live", "polite");
    area.className = "fixed bottom-4 right-4 left-4 sm:left-auto sm:w-96 z-50 flex flex-col gap-2";
    document.body.append(area);
  }
  return area;
}

function showToast(message, kind = "error") {
  const toast = document.createElement("div");
  toast.className =
    "flex items-start justify-between gap-3 rounded-md px-4 py-3 text-sm font-medium text-white shadow-lg " +
    (kind === "error" ? "bg-urgent" : "bg-navy");

  const text = document.createElement("span");
  text.textContent = message;
  const close = document.createElement("button");
  close.type = "button";
  close.textContent = "Close";
  close.className = "underline underline-offset-2";
  close.onclick = () => toast.remove();

  toast.append(text, close);
  toastArea().append(toast);
  setTimeout(() => toast.remove(), TOAST_LIFETIME_MS);
}

/** Runs something the person clicked; shows a toast either way. Returns true if it worked. */
async function runAction(action, successMessage) {
  try {
    await action();
    showToast(successMessage, "success");
    return true;
  } catch (error) {
    showToast(error.message);
    return false;
  }
}
