/* index.html: sign in and bank officer signup. */

// Only offered on the page in mock mode. They do not exist on the real server.
const MOCK_LOGINS = [
  { label: "Admin", email: "admin@goldenhour.test" },
  { label: "Byte City Bank officer", email: "officer@bcb.test" },
  { label: "Neon Bank officer", email: "officer@neon.test" },
  { label: "Officer not approved yet", email: "sadia@ohb.test" },
];
const MOCK_LOGIN_PASSWORD = "demo1234";

function loginPage() {
  const sessionEnded = new URLSearchParams(location.search).get("expired") === "1";
  return {
    view: "login", // login | signup | waiting
    busy: false,
    error: sessionEnded ? "Your session has ended. Sign in again." : "",
    login: { email: "", password: "" },
    signup: { name: "", email: "", password: "", bank_id: "" },

    init() {
      const user = session.get();
      if (user) location.replace(session.homePage(user));
    },

    show(view) {
      this.view = view;
      this.error = "";
    },

    fillMockLogin(email) {
      this.login = { email, password: MOCK_LOGIN_PASSWORD };
    },

    /** Runs one form request and shows its error next to the form. */
    async send(action) {
      this.busy = true;
      this.error = "";
      try {
        await action();
      } catch (error) {
        this.error = error.message;
      } finally {
        this.busy = false;
      }
    },

    submitLogin() {
      return this.send(async () => {
        const user = await api.post("/auth/login", this.login);
        session.save(user);
        location.href = session.homePage(user);
      });
    },

    submitSignup() {
      return this.send(async () => {
        await api.post("/auth/signup", this.signup);
        this.signup.password = "";
        this.view = "waiting";
      });
    },
  };
}
