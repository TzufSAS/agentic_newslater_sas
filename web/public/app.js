// SAS updates: subscription page.
// Passwordless email-link sign-in, then one Firestore document per subscriber.
// No build step: the Firebase SDK is loaded as ES modules from the CDN the CSP allows.

import { FIREBASE_CONFIG, SDK_VERSION, DOMAIN_SHA256 } from "./config.js";

const SDK_BASE = `https://www.gstatic.com/firebasejs/${SDK_VERSION}/`;
const EMAIL_KEY = "sas-digest.signin-email";

// ---------------------------------------------------------------------------
// Hebrew copy that is built in code (static copy lives in index.html)
// ---------------------------------------------------------------------------

const TEXT = {
  emailInvalid: "כתובת האימייל אינה תקינה",
  // The address sits in its own LTR island so "@" and "." stay in place inside the Hebrew line.
  linkSent: (email) => [
    "שלחנו קישור כניסה לכתובת ",
    h("bdi", { dir: "ltr", text: email }),
    ". אם הוא לא מגיע תוך כמה דקות, כדאי לבדוק גם בתיקיית דואר הזבל.",
  ],
  linkExpired: "הקישור כבר לא בתוקף. אפשר לבקש קישור חדש.",
  registered:
    "נרשמת! מייל הפתיחה יגיע בבוקר יום העבודה הבא, ואחריו העדכונים לפי התדירות שבחרת.",
  generic: "משהו השתבש. אפשר לנסות שוב בעוד רגע.",
  network: "אין חיבור לרשת. כדאי לבדוק את החיבור ולנסות שוב.",
  tooMany: "בוצעו יותר מדי ניסיונות. כדאי לנסות שוב בעוד כמה דקות.",
  saved: "השינויים נשמרו. הם יחולו מהעדכון הבא.",
  resubscribed: "ההרשמה חודשה. העדכונים יגיעו שוב לפי התדירות שבחרתם.",
  previewOnly: "מצב תצוגה בלבד — לא נשמר",
  submit: "הרשמה",
  save: "שמירת השינויים",
  formTitleNew: "הרשמה לעדכונים",
  formTitleEdit: "עריכת ההרשמה",
  wholeGroupNote: "כולל נושאים שיתווספו בעתיד",
  wholeGroupPill: "כל הקבוצה",
  summaryExisting: "כבר נרשמת לעדכונים",
  summaryNew: "ההרשמה שלך",
  hintNeedTopic: "בחרו לפחות נושא אחד",
  hintNeedOtherTopic: "בחרו לפחות נושא אחד נוסף",
  hintNeedCadence: "בחרו תדירות",
  hintNeedLang: "בחרו שפה",
  hintOne: "נבחר נושא אחד",
  hintMany: (n) => `נבחרו ${n} נושאים`,
};

const CADENCES = {
  daily: { label: "יומי", when: "בימים א׳–ה׳ בבוקר" },
  weekly: { label: "שבועי", when: "כל יום ראשון בבוקר" },
  monthly: { label: "חודשי", when: "ביום ראשון הראשון בכל חודש" },
};

// The email language, stored as `lang`. The English text is an LTR island inside the RTL page.
// A subscriber document without `lang` predates the choice and gets English.
const LANGS = {
  he: { label: "עברית", when: "התקציר בעברית, עם קישורים למקורות באנגלית" },
  en: { label: "English", when: "Everything in English", ltr: true },
};
const DEFAULT_LANG = "he";
const LEGACY_LANG = "en";

// ---------------------------------------------------------------------------
// Small DOM helpers
// ---------------------------------------------------------------------------

const $ = (id) => document.getElementById(id);

function h(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === undefined || value === null || value === false) continue;
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value;
    else if (key === "title") node.title = value;
    else node.setAttribute(key, value === true ? "" : value);
  }
  node.append(...children.filter(Boolean));
  return node;
}

function show(name, { focus = false } = {}) {
  for (const section of document.querySelectorAll("[data-view]")) {
    section.hidden = section.dataset.view !== name;
  }
  if (!focus) return;
  window.scrollTo({ top: 0 });
  const target = {
    email: $("email"),
    confirm: $("confirm-email"),
    form: $("form-title"),
    summary: $("summary-title"),
    cancel: $("cancel-title"),
    cancelled: $("cancelled-title"),
  }[name];
  target?.focus({ preventScroll: true });
}

let statusTimer = 0;

// Writes into the one persistent live region. The short delay makes a repeated
// message (for example after "send again") announce again. The message is a string or a list of
// strings and nodes.
function setStatus(message, kind = "info") {
  const region = $("status");
  clearTimeout(statusTimer);
  region.replaceChildren();
  if (!message) return;
  statusTimer = setTimeout(() => {
    region.append(h("p", { class: `notice notice-${kind}` }, ...[message].flat()));
  }, 60);
}

function setFieldError(input, errorEl, message) {
  if (message) {
    errorEl.textContent = message;
    errorEl.hidden = false;
    input.setAttribute("aria-invalid", "true");
  } else {
    errorEl.textContent = "";
    errorEl.hidden = true;
    input.removeAttribute("aria-invalid");
  }
}

function setBusy(button, busy) {
  button.disabled = busy;
  if (busy) button.setAttribute("aria-busy", "true");
  else button.removeAttribute("aria-busy");
}

function remembered(email) {
  try {
    if (email === undefined) return localStorage.getItem(EMAIL_KEY) || "";
    if (email === null) localStorage.removeItem(EMAIL_KEY);
    else localStorage.setItem(EMAIL_KEY, email);
  } catch {
    // Private mode or blocked storage: the page works without it.
  }
  return "";
}

// ---------------------------------------------------------------------------
// Email validation: address shape + SHA-256 of the lower-cased domain part
// ---------------------------------------------------------------------------

async function sha256Hex(text) {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, "0")).join("");
}

// Returns the trimmed address when it is acceptable, otherwise "".
async function acceptedEmail(raw) {
  const email = raw.trim();
  if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) return "";
  const domain = email.slice(email.lastIndexOf("@") + 1).toLowerCase();
  const hash = await sha256Hex(domain);
  return hash === DOMAIN_SHA256.toLowerCase() ? email : "";
}

function friendlyError(err) {
  switch (err?.code) {
    case "auth/network-request-failed":
    case "unavailable":
      return TEXT.network;
    case "auth/too-many-requests":
      return TEXT.tooMany;
    default:
      return TEXT.generic;
  }
}

// ---------------------------------------------------------------------------
// Topics: the form (new or edit), and the summary
// ---------------------------------------------------------------------------

// A group is either a subject (sub-topics as chips) or a source filter ("filter": true, no
// sub-topics, e.g. GitHub code updates): one checkbox that adds that source to the chosen
// subjects. A filter is never "a topic" on its own: at least one subject is still required.
async function fetchTopics() {
  const response = await fetch("topics.json", { cache: "no-cache" });
  if (!response.ok) throw new Error(`topics.json: HTTP ${response.status}`);
  const data = await response.json();
  const groups = (data.groups || []).filter(
    (g) => g.filter === true || (Array.isArray(g.topics) && g.topics.length),
  );
  return { groups };
}

// Four weeks of Sun..Sat. Sunday is the first cell, which RTL puts on the start side.
function calendarGlyph(cadence) {
  const cells = [];
  for (let week = 0; week < 4; week += 1) {
    for (let day = 0; day < 7; day += 1) {
      let cls = "cell";
      if (day >= 5) cls += " cell-weekend";
      else if (
        cadence === "daily" ||
        (cadence === "weekly" && day === 0) ||
        (cadence === "monthly" && day === 0 && week === 0)
      ) {
        cls += " cell-on";
      }
      cells.push(h("span", { class: cls }));
    }
  }
  return h("span", { class: "cal", "aria-hidden": "true" }, ...cells);
}

function renderFilterGroup(group) {
  const nameId = `group-${group.id}`;
  const noteId = `group-note-${group.id}`;
  const check = h("input", {
    type: "checkbox",
    class: "filter-check vh",
    value: group.id,
    "aria-describedby": group.note_he ? noteId : undefined,
  });
  const head = h(
    "label",
    { class: "group-head", title: group.label },
    check,
    h("span", { class: "box", "aria-hidden": "true" }),
    h(
      "span",
      { class: "group-text" },
      h("span", { class: "group-name", id: nameId, text: group.label_he }),
      group.note_he ? h("span", { class: "filter-note", id: noteId, text: group.note_he }) : null,
    ),
  );
  return h(
    "div",
    { class: "group group-filter", role: "group", "aria-labelledby": nameId, "data-group": group.id },
    head,
  );
}

function renderGroup(group) {
  if (group.filter) return renderFilterGroup(group);
  const groupCheck = h("input", { type: "checkbox", class: "group-check vh" });
  const nameId = `group-${group.id}`;
  const note = h("span", { class: "group-note", text: TEXT.wholeGroupNote, hidden: true });
  const head = h(
    "label",
    { class: "group-head", title: group.label },
    groupCheck,
    h("span", { class: "box", "aria-hidden": "true" }),
    h("span", { class: "group-text" }, h("span", { class: "group-name", id: nameId, text: group.label_he }), note),
  );
  const chips = h(
    "div",
    { class: "chips" },
    ...group.topics.map((topic) =>
      h(
        "label",
        { class: "chip", title: topic.label },
        h("input", { type: "checkbox", class: "sub-check vh", value: topic.id }),
        h(
          "span",
          { class: "chip-face" },
          h("span", { class: "chip-tick", "aria-hidden": "true" }),
          h("span", { text: topic.label_he }),
        ),
      ),
    ),
  );
  return h(
    "div",
    { class: "group", role: "group", "aria-labelledby": nameId, "data-group": group.id },
    head,
    chips,
  );
}

function renderCadence([value, info]) {
  return h(
    "label",
    { class: "cadence" },
    h("input", { type: "radio", name: "cadence", value, class: "vh" }),
    h(
      "span",
      { class: "cadence-face" },
      h("span", { class: "radio-mark", "aria-hidden": "true" }),
      h("span", { class: "cadence-name", text: info.label }),
      h("span", { class: "cadence-when", text: info.when }),
      calendarGlyph(value),
    ),
  );
}

function langText(info, text) {
  return info.ltr ? h("bdi", { dir: "ltr", text }) : text;
}

function renderLang([value, info]) {
  return h(
    "label",
    { class: "cadence cadence-plain" },
    h("input", { type: "radio", name: "lang", value, class: "vh", checked: value === DEFAULT_LANG }),
    h(
      "span",
      { class: "cadence-face" },
      h("span", { class: "radio-mark", "aria-hidden": "true" }),
      h("span", { class: "cadence-name" }, langText(info, info.label)),
      h("span", { class: "cadence-when" }, langText(info, info.when)),
    ),
  );
}

function syncGroup(groupEl) {
  const filter = groupEl.querySelector(".filter-check");
  if (filter) {
    groupEl.classList.toggle("is-on", filter.checked);
    return;
  }
  const subs = Array.from(groupEl.querySelectorAll(".sub-check"));
  const checked = subs.filter((c) => c.checked).length;
  const box = groupEl.querySelector(".group-check");
  const whole = checked === subs.length;
  box.checked = whole;
  box.indeterminate = checked > 0 && !whole;
  groupEl.classList.toggle("is-whole", whole);
  groupEl.querySelector(".group-note").hidden = !whole;
}

// A fully checked group is stored as its group id; otherwise the checked sub-topic ids.
// A ticked source filter group is stored as its group id.
function selectedTopics() {
  const ids = [];
  for (const groupEl of document.querySelectorAll("#groups .group")) {
    const filter = groupEl.querySelector(".filter-check");
    if (filter) {
      if (filter.checked) ids.push(filter.value);
      continue;
    }
    const subs = Array.from(groupEl.querySelectorAll(".sub-check"));
    const checked = subs.filter((c) => c.checked);
    if (subs.length && checked.length === subs.length) ids.push(groupEl.dataset.group);
    else ids.push(...checked.map((c) => c.value));
  }
  return ids;
}

function selectedCadence() {
  return document.querySelector('#cadences input[name="cadence"]:checked')?.value || "";
}

function selectedLang() {
  return document.querySelector('#langs input[name="lang"]:checked')?.value || "";
}

// Subject sub-topics only: a source filter group does not count as a topic.
function subjectCount() {
  return document.querySelectorAll("#groups .sub-check:checked").length;
}

function updateSubmitState() {
  const count = subjectCount();
  const filters = document.querySelectorAll("#groups .filter-check:checked").length;
  const cadence = selectedCadence();
  const lang = selectedLang();
  const hint = $("action-hint");
  if (!count) hint.textContent = filters ? TEXT.hintNeedOtherTopic : TEXT.hintNeedTopic;
  else if (!cadence) hint.textContent = TEXT.hintNeedCadence;
  else if (!lang) hint.textContent = TEXT.hintNeedLang;
  else hint.textContent = count === 1 ? TEXT.hintOne : TEXT.hintMany(count);
  $("submit-btn").disabled = !(count && cadence && lang) || $("subscribe-form").dataset.busy === "1";
}

// Ticks the form to match a stored record: a group id ticks the whole group (or the source filter),
// a sub-topic id its chip. Ids the form does not show (retired or unknown) are left out, so saving
// drops them. A record without `lang` predates the choice and shows English.
function fillForm(record) {
  const ids = new Set(record.topics || []);
  for (const groupEl of document.querySelectorAll("#groups .group")) {
    const whole = ids.has(groupEl.dataset.group);
    for (const box of groupEl.querySelectorAll(".filter-check, .sub-check")) {
      box.checked = whole || ids.has(box.value);
    }
    syncGroup(groupEl);
  }
  const lang = record.lang || LEGACY_LANG;
  for (const radio of document.querySelectorAll('#cadences input[name="cadence"]')) {
    radio.checked = radio.value === record.cadence;
  }
  for (const radio of document.querySelectorAll('#langs input[name="lang"]')) {
    radio.checked = radio.value === lang;
  }
}

// An empty form for a new subscriber, or, given their record, the form filled in to edit it
// (a "save" button and a way back to the summary).
function renderForm(topics, record = null) {
  $("groups").replaceChildren(...topics.groups.map(renderGroup));
  $("cadences").replaceChildren(...Object.entries(CADENCES).map(renderCadence));
  $("langs").replaceChildren(...Object.entries(LANGS).map(renderLang));
  if (record) fillForm(record);
  const form = $("subscribe-form");
  form.dataset.mode = record ? "edit" : "create";
  form.dataset.busy = "0";
  $("form-title").textContent = record ? TEXT.formTitleEdit : TEXT.formTitleNew;
  $("submit-btn").textContent = record ? TEXT.save : TEXT.submit;
  $("form-back").hidden = !record;
  updateSubmitState();
}

// fresh: the record was just written on this page (signed up, saved or resubscribed).
function renderSummary(topics, record, { fresh }) {
  const wholeGroups = new Map(topics.groups.map((g) => [g.id, g]));
  const subTopics = new Map(topics.groups.flatMap((g) => g.topics.map((t) => [t.id, t])));

  const pills = [];
  for (const id of new Set(record.topics || [])) {
    const group = wholeGroups.get(id);
    const topic = subTopics.get(id);
    if (group?.filter) {
      pills.push(h("li", { class: "pill", title: group.label, text: group.label_he }));
    } else if (group) {
      pills.push(
        h(
          "li",
          { class: "pill", title: group.label },
          group.label_he,
          h("span", { class: "pill-note", text: TEXT.wholeGroupPill }),
        ),
      );
    } else if (topic) {
      pills.push(h("li", { class: "pill", title: topic.label, text: topic.label_he }));
    }
  }
  $("summary-topics").replaceChildren(...pills);

  const info = CADENCES[record.cadence];
  $("summary-cadence").replaceChildren(
    ...(info
      ? [
          calendarGlyph(record.cadence),
          h(
            "div",
            {},
            h("span", { class: "cadence-line-name", text: info.label }),
            h("span", { class: "cadence-line-when", text: info.when }),
          ),
        ]
      : []),
  );
  const lang = LANGS[record.lang || LEGACY_LANG];
  $("summary-lang").replaceChildren(
    ...(lang ? [h("span", { class: "cadence-line-name" }, langText(lang, lang.label))] : []),
  );
  $("summary-title").textContent = fresh ? TEXT.summaryNew : TEXT.summaryExisting;
}

function wireFormEvents() {
  const groups = $("groups");
  groups.addEventListener("change", (event) => {
    const target = event.target;
    const groupEl = target.closest(".group");
    if (!groupEl) return;
    if (target.classList.contains("group-check")) {
      for (const sub of groupEl.querySelectorAll(".sub-check")) sub.checked = target.checked;
    }
    syncGroup(groupEl);
    updateSubmitState();
  });
  $("cadences").addEventListener("change", updateSubmitState);
  $("langs").addEventListener("change", updateSubmitState);
}

// ---------------------------------------------------------------------------
// Preview mode (#preview-form, #preview-summary, #preview-edit, #preview-cancel,
// #preview-cancelled): no Firebase, no SDK, nothing saved
// ---------------------------------------------------------------------------

const PREVIEWS = {
  "#preview-form": "form",
  "#preview-summary": "summary",
  "#preview-edit": "edit",
  "#preview-cancel": "cancel",
  "#preview-cancelled": "cancelled",
};

function previewKind() {
  return PREVIEWS[location.hash] || "";
}

function sampleRecord(topics) {
  const [first, second] = topics.groups.filter((g) => !g.filter);
  const ids = [first.id];
  if (second) ids.push(...second.topics.slice(0, 2).map((t) => t.id));
  const filter = topics.groups.find((g) => g.filter);
  if (filter) ids.push(filter.id);
  return { topics: ids, cadence: "weekly", lang: DEFAULT_LANG };
}

async function startPreview(kind, topicsPromise) {
  $("preview-flag").hidden = false;
  show("loading");
  let topics;
  try {
    topics = await topicsPromise;
  } catch (err) {
    console.error(err);
    setStatus(TEXT.generic, "error");
    show("fatal");
    return;
  }
  // Anything that would save only says so; the other buttons move between the previews.
  const previewOnly = (event) => {
    event.preventDefault();
    setStatus(TEXT.previewOnly, "info");
  };
  const goTo = (hash) => () => {
    location.hash = hash;
  };
  $("subscribe-form").addEventListener("submit", previewOnly);
  $("cancel-confirm").addEventListener("click", previewOnly);
  $("resubscribe").addEventListener("click", previewOnly);
  $("edit-sub").addEventListener("click", goTo("#preview-edit"));
  $("cancel-sub").addEventListener("click", goTo("#preview-cancel"));
  $("form-back").addEventListener("click", goTo("#preview-summary"));
  $("cancel-back").addEventListener("click", goTo("#preview-summary"));

  const record = sampleRecord(topics);
  if (kind === "form") {
    renderForm(topics);
    $("submit-btn").textContent = TEXT.previewOnly;
    show("form");
  } else if (kind === "edit") {
    renderForm(topics, record);
    show("form");
  } else if (kind === "cancel" || kind === "cancelled") {
    show(kind);
  } else {
    renderSummary(topics, record, { fresh: false });
    show("summary");
  }
}

// ---------------------------------------------------------------------------
// Real flow: Firebase email-link sign-in, then read/create/update subscribers/{uid}
// ---------------------------------------------------------------------------

async function loadSdk() {
  const [app, auth, firestore] = await Promise.all([
    import(`${SDK_BASE}firebase-app.js`),
    import(`${SDK_BASE}firebase-auth.js`),
    import(`${SDK_BASE}firebase-firestore.js`),
  ]);
  return { ...app, ...auth, ...firestore };
}

async function startApp(topicsPromise) {
  show("loading");
  topicsPromise.catch(() => {}); // handled where the topics are needed

  let sdk;
  try {
    sdk = await loadSdk();
  } catch (err) {
    console.error(err);
    setStatus(TEXT.generic, "error");
    show("fatal");
    return;
  }

  const app = sdk.initializeApp(FIREBASE_CONFIG);
  // initializeAuth without a popup/redirect resolver: getAuth() would load apis.google.com on
  // mobile browsers, which the page's CSP blocks and email-link sign-in doesn't need.
  const auth = sdk.initializeAuth(app, {
    persistence: [sdk.indexedDBLocalPersistence, sdk.browserLocalPersistence],
  });
  auth.languageCode = "he";
  const db = sdk.getFirestore(app);

  let linkPending = sdk.isSignInWithEmailLink(auth, location.href); // an email link is being completed
  let signedOutByUser = false;
  let handledUid = null; // the signed-in user the screens already reflect
  let pendingEmail = ""; // the address a link was just sent to
  let record = null; // the signed-in user's subscriber document as last read or written

  const stripLinkFromUrl = () => history.replaceState(null, "", location.pathname);

  async function sendLink(email) {
    await sdk.sendSignInLinkToEmail(auth, email, {
      url: location.origin + location.pathname,
      handleCodeInApp: true,
    });
    remembered(email);
  }

  async function onUser(user, { focus }) {
    handledUid = user.uid;
    setStatus("");
    $("session-email").textContent = user.email || "";
    $("session").hidden = false;
    show("loading");
    try {
      const topics = await topicsPromise;
      const snapshot = await sdk.getDoc(sdk.doc(db, "subscribers", user.uid));
      record = snapshot.exists() ? snapshot.data() : null;
      if (record) {
        showRecord(topics, { focus });
      } else {
        renderForm(topics);
        show("form", { focus });
      }
    } catch (err) {
      console.error(err);
      setStatus(friendlyError(err), "error");
      show("fatal");
    }
  }

  // An existing subscription: the summary, or the cancelled state when it is inactive (the digest
  // skips `active: false` and nothing else, so a record without `active` shows as subscribed).
  function showRecord(topics, { focus }) {
    if (record.active === false) {
      show("cancelled", { focus });
    } else {
      renderSummary(topics, record, { fresh: false });
      show("summary", { focus });
    }
  }

  // Writes `changes` to the signed-in user's document, always with the server's updated_at; the
  // rules allow only the choices and `active` to change. Keeps `record` in step.
  async function updateRecord(changes) {
    const user = auth.currentUser;
    if (!user) throw new Error("not signed in");
    await sdk.updateDoc(sdk.doc(db, "subscribers", user.uid), {
      ...changes,
      updated_at: sdk.serverTimestamp(),
    });
    record = { ...record, ...changes };
  }

  async function completeSignIn(email) {
    linkPending = true;
    show("loading");
    try {
      const credential = await sdk.signInWithEmailLink(auth, email, location.href);
      stripLinkFromUrl();
      remembered(null);
      linkPending = false;
      await onUser(credential.user, { focus: true });
    } catch (err) {
      const code = err?.code;
      if (code === "auth/invalid-action-code" || code === "auth/expired-action-code") {
        linkPending = false;
        stripLinkFromUrl();
        setStatus(TEXT.linkExpired, "error");
        show("email", { focus: true });
      } else if (code === "auth/invalid-email") {
        // The typed address is not the one the link was sent to; stay on this screen.
        setFieldError($("confirm-email"), $("confirm-error"), TEXT.emailInvalid);
        show("confirm", { focus: true });
      } else {
        linkPending = false;
        console.error(err);
        setStatus(friendlyError(err), "error");
        show("email");
      }
    }
  }

  // --- Screen 1: email entry
  $("email-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const input = $("email");
    const button = $("email-submit");
    setFieldError(input, $("email-error"), "");
    setStatus("");
    let email = "";
    try {
      email = await acceptedEmail(input.value);
    } catch (err) {
      console.error(err);
      setStatus(TEXT.generic, "error");
      return;
    }
    if (!email) {
      setFieldError(input, $("email-error"), TEXT.emailInvalid);
      input.focus();
      return;
    }
    setBusy(button, true);
    try {
      await sendLink(email);
      pendingEmail = email;
      setStatus(TEXT.linkSent(email), "info");
      show("sent");
    } catch (err) {
      console.error(err);
      setStatus(friendlyError(err), "error");
    } finally {
      setBusy(button, false);
    }
  });

  $("email").addEventListener("input", () => setFieldError($("email"), $("email-error"), ""));

  // --- Screen 1b: link sent
  $("resend").addEventListener("click", async () => {
    const button = $("resend");
    const email = pendingEmail || remembered();
    if (!email) {
      show("email", { focus: true });
      return;
    }
    setBusy(button, true);
    try {
      await sendLink(email);
      setStatus(TEXT.linkSent(email), "info");
    } catch (err) {
      console.error(err);
      setStatus(friendlyError(err), "error");
    } finally {
      setBusy(button, false);
    }
  });

  $("change-address").addEventListener("click", () => {
    setStatus("");
    show("email", { focus: true });
  });

  // --- Screen 2: link opened somewhere that does not remember the address
  $("confirm-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const input = $("confirm-email");
    setFieldError(input, $("confirm-error"), "");
    let email = "";
    try {
      email = await acceptedEmail(input.value);
    } catch (err) {
      console.error(err);
      setStatus(TEXT.generic, "error");
      return;
    }
    if (!email) {
      setFieldError(input, $("confirm-error"), TEXT.emailInvalid);
      input.focus();
      return;
    }
    setStatus("");
    await completeSignIn(email);
  });

  $("confirm-email").addEventListener("input", () =>
    setFieldError($("confirm-email"), $("confirm-error"), ""),
  );

  $("confirm-back").addEventListener("click", () => {
    stripLinkFromUrl();
    linkPending = false;
    setStatus("");
    show("email", { focus: true });
  });

  // --- Screen 3a: create the subscription, or save the edited one
  async function createSubscription(user, choices) {
    const ref = sdk.doc(db, "subscribers", user.uid);
    try {
      await sdk.setDoc(ref, {
        email: user.email,
        ...choices,
        created_at: sdk.serverTimestamp(),
        active: true,
      });
      record = { email: user.email, ...choices, active: true };
      renderSummary(await topicsPromise, record, { fresh: true });
      setStatus(TEXT.registered, "success");
      show("summary", { focus: true });
    } catch (err) {
      console.error(err);
      let existing = null;
      try {
        // Another tab may have created the subscription first; then just show it.
        const snapshot = await sdk.getDoc(ref);
        if (snapshot.exists()) existing = snapshot.data();
      } catch (readErr) {
        console.error(readErr);
      }
      if (existing) {
        record = existing;
        setStatus("");
        showRecord(await topicsPromise, { focus: true });
      } else {
        setStatus(friendlyError(err), "error");
      }
    }
  }

  // On failure the form stays as it is, with the error.
  async function saveChanges(choices) {
    try {
      await updateRecord(choices);
      renderSummary(await topicsPromise, record, { fresh: true });
      setStatus(TEXT.saved, "success");
      show("summary", { focus: true });
    } catch (err) {
      console.error(err);
      setStatus(friendlyError(err), "error");
    }
  }

  $("subscribe-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = $("subscribe-form");
    if (form.dataset.busy === "1") return;
    const user = auth.currentUser;
    const choices = { topics: selectedTopics(), cadence: selectedCadence(), lang: selectedLang() };
    if (!user || !subjectCount() || !choices.cadence || !choices.lang) return;

    form.dataset.busy = "1";
    updateSubmitState();
    setBusy($("submit-btn"), true);
    $("form-back").disabled = true;
    try {
      if (form.dataset.mode === "edit") await saveChanges(choices);
      else await createSubscription(user, choices);
    } finally {
      form.dataset.busy = "0";
      setBusy($("submit-btn"), false);
      $("form-back").disabled = false;
      updateSubmitState();
    }
  });

  const backToSummary = () => {
    setStatus("");
    show("summary", { focus: true });
  };

  $("form-back").addEventListener("click", backToSummary);

  // --- Screen 3b: the summary's actions
  $("edit-sub").addEventListener("click", async () => {
    if (!record) return;
    setStatus("");
    renderForm(await topicsPromise, record);
    show("form", { focus: true });
  });

  $("cancel-sub").addEventListener("click", () => {
    setStatus("");
    show("cancel", { focus: true });
  });

  // --- Screen 3c: confirm cancelling. The document stays, with active == false.
  $("cancel-back").addEventListener("click", backToSummary);

  $("cancel-confirm").addEventListener("click", async () => {
    const button = $("cancel-confirm");
    setBusy(button, true);
    $("cancel-back").disabled = true;
    try {
      await updateRecord({ active: false });
      setStatus("");
      show("cancelled", { focus: true });
    } catch (err) {
      console.error(err);
      setStatus(friendlyError(err), "error");
    } finally {
      setBusy(button, false);
      $("cancel-back").disabled = false;
    }
  });

  // --- Screen 3d: cancelled; resubscribing brings back the previous choices
  $("resubscribe").addEventListener("click", async () => {
    const button = $("resubscribe");
    setBusy(button, true);
    try {
      await updateRecord({ active: true });
      renderSummary(await topicsPromise, record, { fresh: true });
      setStatus(TEXT.resubscribed, "success");
      show("summary", { focus: true });
    } catch (err) {
      console.error(err);
      setStatus(friendlyError(err), "error");
    } finally {
      setBusy(button, false);
    }
  });

  // --- Sign out
  $("signout").addEventListener("click", async () => {
    try {
      signedOutByUser = true;
      await sdk.signOut(auth);
    } catch (err) {
      signedOutByUser = false;
      console.error(err);
      setStatus(TEXT.generic, "error");
    }
  });

  $("retry").addEventListener("click", () => location.reload());

  // --- Session state. While an email link is being completed, auth callbacks are ignored.
  sdk.onAuthStateChanged(auth, (user) => {
    if (linkPending) return;
    if (user) {
      if (user.uid !== handledUid) onUser(user, { focus: false });
    } else {
      handledUid = null;
      record = null;
      $("session").hidden = true;
      $("session-email").textContent = "";
      show("email", { focus: signedOutByUser });
      if (signedOutByUser) setStatus("");
      signedOutByUser = false;
    }
  });

  if (linkPending) {
    const stored = remembered();
    if (stored) await completeSignIn(stored);
    else show("confirm");
  }
}

// ---------------------------------------------------------------------------
// Start
// ---------------------------------------------------------------------------

wireFormEvents();
const topicsPromise = fetchTopics();
const preview = previewKind();

if (preview) {
  startPreview(preview, topicsPromise);
} else {
  startApp(topicsPromise);
}

// Switching between a preview and the real page needs a clean start.
window.addEventListener("hashchange", () => {
  if (preview || previewKind()) location.reload();
});
