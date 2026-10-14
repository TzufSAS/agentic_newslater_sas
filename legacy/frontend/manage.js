/**
 * SAS Content Digest — Manage Subscription Logic
 * Handles email lookup with verification code, subscription editing, and unsubscribe.
 */

let currentEmail = "";
let timerInterval = null;
const SESSION_STORAGE_KEY = "sas_manage_session_token";

function getStoredSessionToken() {
    try {
        return localStorage.getItem(SESSION_STORAGE_KEY) || "";
    } catch (_) {
        return "";
    }
}

function storeSessionToken(token) {
    if (!token) return;
    try {
        localStorage.setItem(SESSION_STORAGE_KEY, token);
    } catch (_) {
        // Ignore storage failures and continue with in-memory flow.
    }
}

function clearStoredSessionToken() {
    try {
        localStorage.removeItem(SESSION_STORAGE_KEY);
    } catch (_) {
        // Ignore storage failures.
    }
}

function appendSessionToManageLinks(token) {
    if (!token) return;
    const links = document.querySelectorAll('a[href="/manage.html"], a.manage-link');
    links.forEach((link) => {
        link.href = `/manage.html?session=${encodeURIComponent(token)}`;
    });
}

document.addEventListener("DOMContentLoaded", () => {
    const lookupForm = document.getElementById("lookup-form");
    const codeForm = document.getElementById("code-form");
    const editForm = document.getElementById("edit-form");

    lookupForm.addEventListener("submit", handleSendCode);
    codeForm.addEventListener("submit", handleVerifyCode);
    editForm.addEventListener("submit", handleSave);

    // Check for session token in URL (from registration flow)
    const params = new URLSearchParams(window.location.search);
    const sessionToken = params.get("session") || getStoredSessionToken();
    if (sessionToken) {
        validateSessionToken(sessionToken);
    }
});


// ── Step 1: Send verification code ──────────────────────────

async function handleSendCode(e) {
    e.preventDefault();

    const emailInput = document.getElementById("lookup-email");
    const email = emailInput.value.trim().toLowerCase();
    const errorEl = document.getElementById("lookup-error");

    if (!email || !email.endsWith("@miac.com")) {
        errorEl.textContent = "Please enter a valid @miac.com email";
        return;
    }
    errorEl.textContent = "";

    const btn = document.getElementById("lookup-btn");
    setButtonLoading(btn, true);

    try {
        const response = await fetch("/api/send-access-code", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ email }),
        });

        const data = await response.json();

        if (!response.ok) {
            errorEl.textContent = data.detail || "Something went wrong.";
            setButtonLoading(btn, false);
            return;
        }

        currentEmail = email;
        showCodeStep();
    } catch (err) {
        console.error("Send code error:", err);
        errorEl.textContent = "Network error. Please try again.";
    } finally {
        setButtonLoading(btn, false);
    }
}


function showCodeStep() {
    document.getElementById("lookup-card").style.display = "none";
    document.getElementById("code-card").style.display = "block";
    document.getElementById("code-message").textContent =
        `We sent a 6-digit code to ${currentEmail}. Enter it below.`;
    document.getElementById("code-input").focus();

    // Start countdown timer
    let seconds = 60;
    document.getElementById("timer-seconds").textContent = seconds;

    if (timerInterval) clearInterval(timerInterval);
    timerInterval = setInterval(() => {
        seconds--;
        document.getElementById("timer-seconds").textContent = seconds;
        if (seconds <= 0) {
            clearInterval(timerInterval);
            document.getElementById("code-timer").innerHTML = "<strong>Code expired.</strong> Request a new one.";
        }
    }, 1000);
}


// ── Step 2: Verify code ──────────────────────────────────────

async function handleVerifyCode(e) {
    e.preventDefault();

    const code = document.getElementById("code-input").value.trim();
    const errorEl = document.getElementById("code-error");

    if (!code || code.length !== 6) {
        errorEl.textContent = "Please enter the 6-digit code";
        return;
    }
    errorEl.textContent = "";

    const btn = document.getElementById("verify-btn");
    setButtonLoading(btn, true);

    try {
        const response = await fetch("/api/verify-access-code", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ email: currentEmail, code }),
        });

        const data = await response.json();

        if (!response.ok) {
            errorEl.textContent = data.detail || "Invalid code.";
            setButtonLoading(btn, false);
            return;
        }

        if (data.session_token) {
            storeSessionToken(data.session_token);
            appendSessionToManageLinks(data.session_token);
        }

        if (timerInterval) clearInterval(timerInterval);
        showEditForm(data);
    } catch (err) {
        console.error("Verify error:", err);
        errorEl.textContent = "Network error. Please try again.";
        setButtonLoading(btn, false);
    }
}


async function resendCode() {
    try {
        const response = await fetch("/api/send-access-code", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ email: currentEmail }),
        });

        if (response.ok) {
            document.getElementById("code-error").textContent = "";
            document.getElementById("code-input").value = "";
            showCodeStep(); // Restart timer
            showToast("New code sent!", true);
        }
    } catch (err) {
        console.error("Resend error:", err);
    }
}


// ── Session token auto-authentication ───────────────────────

async function validateSessionToken(token) {
    // Show a loading state on the lookup card
    const lookupCard = document.getElementById("lookup-card");
    const lookupBtn = document.getElementById("lookup-btn");
    if (lookupBtn) setButtonLoading(lookupBtn, true);

    try {
        const response = await fetch("/api/validate-session", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ session_token: token }),
        });

        const data = await response.json();

        if (!response.ok) {
            // Token invalid/expired — fall back to normal flow
            clearStoredSessionToken();
            if (lookupBtn) setButtonLoading(lookupBtn, false);
            // Clean the URL parameter silently
            window.history.replaceState({}, document.title, "/manage.html");
            return;
        }

        // Session valid — set email and jump to edit form
        currentEmail = data.email;
        if (data.session_token) {
            storeSessionToken(data.session_token);
            appendSessionToManageLinks(data.session_token);
        } else {
            storeSessionToken(token);
            appendSessionToManageLinks(token);
        }
        lookupCard.style.display = "none";
        showEditForm(data);

        // Clean the URL parameter
        window.history.replaceState({}, document.title, "/manage.html");
    } catch (err) {
        console.error("Session validation error:", err);
        if (lookupBtn) setButtonLoading(lookupBtn, false);
        window.history.replaceState({}, document.title, "/manage.html");
    }
}

function showEditForm(data) {
    document.getElementById("code-card").style.display = "none";
    document.getElementById("manage-card").style.display = "block";
    document.getElementById("manage-email-display").textContent = `Subscription for ${currentEmail}`;

    // Pre-fill topics
    const topicCheckboxes = document.querySelectorAll('#manage-topics input[name="topics"]');
    topicCheckboxes.forEach((cb) => {
        cb.checked = (data.interest_topics || []).includes(cb.value);
    });

    // Pre-fill products
    const productCheckboxes = document.querySelectorAll('#manage-products input[name="products"]');
    productCheckboxes.forEach((cb) => {
        cb.checked = (data.interest_products || []).includes(cb.value);
    });

    // Pre-fill freetext
    if (data.interest_freetext) {
        document.getElementById("manage-freetext").value = data.interest_freetext;
    }

    // Pre-fill frequency
    if (data.frequency) {
        const radioBtn = document.querySelector(`input[name="frequency"][value="${data.frequency}"]`);
        if (radioBtn) radioBtn.checked = true;
    }
}


async function handleSave(e) {
    e.preventDefault();

    const topics = Array.from(
        document.querySelectorAll('#manage-topics input[name="topics"]:checked')
    ).map((cb) => cb.value);

    const products = Array.from(
        document.querySelectorAll('#manage-products input[name="products"]:checked')
    ).map((cb) => cb.value);

    const freetext = document.getElementById("manage-freetext").value.trim();
    const frequency = document.querySelector('input[name="frequency"]:checked').value;

    const btn = document.getElementById("save-btn");
    setButtonLoading(btn, true);

    try {
        const response = await fetch("/api/subscription", {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                email: currentEmail,
                interest_topics: topics,
                interest_products: products,
                interest_freetext: freetext,
                frequency: frequency,
            }),
        });

        const data = await response.json();

        if (!response.ok) {
            showToast(data.detail || "Update failed");
            setButtonLoading(btn, false);
            return;
        }

        document.getElementById("manage-card").style.display = "none";
        document.getElementById("updated-card").style.display = "block";
        document.getElementById("updated-message").textContent = data.message;
    } catch (err) {
        console.error("Save error:", err);
        showToast("Network error. Please try again.");
        setButtonLoading(btn, false);
    }
}


async function handleUnsubscribe(e) {
    if (e) e.preventDefault();

    if (!currentEmail) {
        showToast("Please verify your email first.");
        return;
    }

    if (!confirm("Are you sure you want to unsubscribe? You will stop receiving digest emails.")) {
        return;
    }

    const btn = document.getElementById("unsubscribe-btn");
    btn.disabled = true;

    try {
        const response = await fetch("/api/unsubscribe", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ email: currentEmail }),
        });

        const data = await response.json();

        if (!response.ok) {
            showToast(data.detail || "Unsubscribe failed");
            btn.disabled = false;
            return;
        }

        clearStoredSessionToken();
        document.getElementById("manage-card").style.display = "none";
        document.getElementById("unsub-card").style.display = "block";
    } catch (err) {
        console.error("Unsubscribe error:", err);
        showToast("Network error. Please try again.");
        btn.disabled = false;
    }
}


// ── Helpers ──────────────────────────────────────────────────

function setButtonLoading(btn, loading) {
    btn.disabled = loading;
    btn.querySelector(".btn-text").style.display = loading ? "none" : "inline";
    btn.querySelector(".btn-loading").style.display = loading ? "inline-flex" : "none";
}


function showToast(message, isSuccess = false) {
    const existing = document.querySelector(".error-toast");
    if (existing) existing.remove();

    const toast = document.createElement("div");
    toast.className = isSuccess ? "success-toast" : "error-toast";
    toast.textContent = message;
    document.body.appendChild(toast);
    setTimeout(() => toast.remove(), 5000);
}
