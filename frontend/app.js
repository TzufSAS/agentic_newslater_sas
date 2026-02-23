/**
 * SAS Content Digest — Frontend Logic
 * Handles form validation, API submission, and UI state transitions.
 */

// Store submitted email for preview digest
let submittedEmail = "";
let verificationToken = null;
let verificationTimer = null;
const SESSION_STORAGE_KEY = "sas_manage_session_token";

function storeSessionToken(token) {
    if (!token) return;
    try {
        localStorage.setItem(SESSION_STORAGE_KEY, token);
    } catch (_) {
        // Ignore storage failures.
    }
}

function getStoredSessionToken() {
    try {
        return localStorage.getItem(SESSION_STORAGE_KEY) || "";
    } catch (_) {
        return "";
    }
}

function appendSessionToManageLinks(token) {
    if (!token) return;
    const links = document.querySelectorAll('a[href="/manage.html"], a.manage-link, #manage-link-success');
    links.forEach((link) => {
        link.href = `/manage.html?session=${encodeURIComponent(token)}`;
    });
}

document.addEventListener("DOMContentLoaded", () => {
    const form = document.getElementById("subscribe-form");
    const submitBtn = document.getElementById("submit-btn");
    const btnText = submitBtn.querySelector(".btn-text");
    const btnLoading = submitBtn.querySelector(".btn-loading");
    const registrationCard = document.getElementById("registration-card");
    const successCard = document.getElementById("success-card");

    form.addEventListener("submit", handleSubmit);

    const existingSessionToken = getStoredSessionToken();
    if (existingSessionToken) {
        appendSessionToManageLinks(existingSessionToken);
    }

    // Real-time email validation
    const emailInput = document.getElementById("email");
    emailInput.addEventListener("blur", () => {
        validateEmail(emailInput.value);
    });

    // Verification listeners
    const verifyBtn = document.getElementById("btn-verify-email");
    if (verifyBtn) verifyBtn.addEventListener("click", sendRegistrationCode);

    const submitCodeBtn = document.getElementById("btn-submit-code");
    if (submitCodeBtn) submitCodeBtn.addEventListener("click", verifyEmailCode);

    async function handleSubmit(e) {
        e.preventDefault();

        // Validate
        const fullName = document.getElementById("full_name").value.trim();
        const email = emailInput.value.trim().toLowerCase();
        const freetext = document.getElementById("interest_freetext").value.trim();

        // Collect checked topics
        const topics = Array.from(
            document.querySelectorAll('input[name="topics"]:checked')
        ).map((cb) => cb.value);

        // Collect checked products
        const products = Array.from(
            document.querySelectorAll('input[name="products"]:checked')
        ).map((cb) => cb.value);

        // Frequency
        const frequency = document.querySelector(
            'input[name="frequency"]:checked'
        ).value;

        // Validate
        let valid = true;

        if (!fullName || fullName.length < 2) {
            showFieldError("name-error", "Please enter your full name");
            valid = false;
        } else {
            clearFieldError("name-error");
        }

        if (!validateEmail(email)) {
            valid = false;
        }

        if (!valid) return;

        // Verify that email is verified
        if (!verificationToken) {
            showToast("Please verify your email address first.");
            return;
        }

        // Show loading state
        setLoading(true);

        try {
            const response = await fetch("/api/subscribe", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    full_name: fullName,
                    email: email,
                    interest_topics: topics,
                    interest_products: products,
                    interest_freetext: freetext,
                    interest_freetext: freetext,
                    frequency: frequency,
                    verification_token: verificationToken,
                }),
            });

            const data = await response.json();

            if (!response.ok) {
                const errorMsg =
                    data.detail || data.message || "Something went wrong";
                showToast(errorMsg);
                setLoading(false);
                return;
            }

            // Success!
            showSuccess(data);
        } catch (err) {
            console.error("Submission error:", err);
            showToast("Network error. Please check your connection and try again.");
            setLoading(false);
        }
    }

    function validateEmail(email) {
        const errorEl = document.getElementById("email-error");
        const input = document.getElementById("email");

        if (!email) {
            showFieldError("email-error", "Email is required");
            input.classList.add("invalid");
            return false;
        }

        if (!email.endsWith("@miac.com")) {
            showFieldError(
                "email-error",
                "Only @miac.com email addresses are allowed"
            );
            input.classList.add("invalid");
            return false;
        }

        const emailRegex = /^[^\s@]+@miac\.com$/;
        if (!emailRegex.test(email)) {
            showFieldError("email-error", "Invalid email format");
            input.classList.add("invalid");
            return false;
        }

        clearFieldError("email-error");
        input.classList.remove("invalid");
        return true;
    }

    function showFieldError(id, msg) {
        const el = document.getElementById(id);
        if (el) el.textContent = msg;
    }

    function clearFieldError(id) {
        const el = document.getElementById(id);
        if (el) el.textContent = "";
    }

    function setLoading(loading) {
        submitBtn.disabled = loading;
        btnText.style.display = loading ? "none" : "inline";
        btnLoading.style.display = loading ? "inline-flex" : "none";
    }

    function showSuccess(data) {
        registrationCard.style.display = "none";
        successCard.style.display = "block";

        if (data.message) {
            document.getElementById("success-message").textContent = data.message;
        }

        // Store the email for preview requests
        submittedEmail = emailInput.value.trim().toLowerCase();

        // If we got a session token, add a manage link that skips re-verification
        if (data.session_token) {
            storeSessionToken(data.session_token);
            appendSessionToManageLinks(data.session_token);

            const manageLink = document.getElementById("manage-link-success");
            if (manageLink) {
                manageLink.href = `/manage.html?session=${encodeURIComponent(data.session_token)}`;
                manageLink.style.display = "inline-block";
            }
        }
    }

    function showToast(message) {
        // Remove any existing toast
        const existing = document.querySelector(".error-toast");
        if (existing) existing.remove();

        const toast = document.createElement("div");
        toast.className = "error-toast";
        toast.textContent = message;
        document.body.appendChild(toast);

        setTimeout(() => toast.remove(), 5000);
    }
});


/**
 * Request a preview digest for the just-registered email.
 * Called from the success card's preview button.
 */
async function requestPreview() {
    if (!submittedEmail) return;

    const btn = document.getElementById("preview-btn");
    const btnText = btn.querySelector(".preview-btn-text");
    const btnLoading = btn.querySelector(".preview-btn-loading");

    // Show loading
    btn.disabled = true;
    btnText.style.display = "none";
    btnLoading.style.display = "inline-flex";

    try {
        const response = await fetch("/api/preview-digest", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ email: submittedEmail }),
        });

        const data = await response.json();

        if (!response.ok) {
            showPreviewResult(data.detail || "Something went wrong", false);
            return;
        }

        showPreviewResult(data.message || "Preview is on its way!", true);
    } catch (err) {
        console.error("Preview error:", err);
        showPreviewResult("Network error. Please try again.", false);
    }
}

function showPreviewResult(message, success) {
    const btn = document.getElementById("preview-btn");
    const hint = document.querySelector(".preview-hint");

    // Replace button with result message
    if (btn) btn.style.display = "none";

    if (hint) {
        hint.textContent = message;
        hint.className = success ? "preview-result success" : "preview-result error";
    }
}

// --- Verification Logic ---

async function sendRegistrationCode(e) {
    if (e) e.preventDefault();

    const emailInput = document.getElementById("email");
    const email = emailInput.value.trim().toLowerCase();

    if (!email || !email.endsWith("@miac.com")) {
        alert("Please enter a valid @miac.com email address first.");
        return;
    }

    const btn = document.getElementById("btn-verify-email");
    const spinner = btn.querySelector(".btn-loading");

    btn.disabled = true;
    spinner.style.display = "inline-flex";

    try {
        const res = await fetch("/api/send-verification-code", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ email }),
        });

        const data = await res.json();

        if (!res.ok) {
            alert(data.detail || "Failed to send code.");
            btn.disabled = false;
            spinner.style.display = "none";
            return;
        }

        // Success: Show UI
        document.getElementById("verification-ui").style.display = "block";
        btn.style.display = "none"; // Hide verify button
        emailInput.disabled = true; // Lock email

        startRegTimer(60);

    } catch (err) {
        console.error(err);
        alert("Network error.");
        btn.disabled = false;
        spinner.style.display = "none";
    }
}

async function verifyEmailCode() {
    const codeInput = document.getElementById("reg-code-input");
    const code = codeInput.value.trim();
    const email = document.getElementById("email").value.trim().toLowerCase();
    const errorEl = document.getElementById("reg-code-error");

    if (!code || code.length !== 6) {
        errorEl.textContent = "Enter a 6-digit code";
        return;
    }
    errorEl.textContent = "";

    const btn = document.getElementById("btn-submit-code");
    btn.disabled = true;
    btn.textContent = "Verifying...";

    try {
        const res = await fetch("/api/verify-email-code", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ email, code }),
        });

        const data = await res.json();

        if (!res.ok) {
            errorEl.textContent = data.detail || "Invalid code";
            btn.disabled = false;
            btn.textContent = "Verify Code";
            return;
        }

        // Success
        verificationToken = data.verification_token;

        if (data.session_token) {
            storeSessionToken(data.session_token);
            appendSessionToManageLinks(data.session_token);
        }

        // Update UI
        document.getElementById("verification-gate").style.display = "none"; // Hide verify UI container? 
        // No, better to hide verify button and ui and show success message in place.
        document.getElementById("verification-ui").style.display = "none";
        document.getElementById("btn-verify-email").style.display = "none";

        // Show success message
        const successMsg = document.getElementById("verification-success-msg");
        successMsg.style.display = "flex";

        // Reveal rest of form
        const prefs = document.getElementById("preferences-section");
        prefs.style.display = "block";
        prefs.scrollIntoView({ behavior: 'smooth' });

    } catch (err) {
        errorEl.textContent = "Network error";
        btn.disabled = false;
        btn.textContent = "Verify Code";
    }
}

async function resendRegistrationCode(e) {
    if (e) e.preventDefault();
    await sendRegistrationCode();
}

function startRegTimer(seconds) {
    let timeLeft = seconds;
    const timerEl = document.getElementById("reg-timer");
    const resendLink = document.getElementById("reg-resend-link");

    resendLink.style.display = "none";
    timerEl.style.display = "inline";

    if (verificationTimer) clearInterval(verificationTimer);

    verificationTimer = setInterval(() => {
        timeLeft--;
        timerEl.textContent = `Code expires in ${timeLeft}s`;

        if (timeLeft <= 0) {
            clearInterval(verificationTimer);
            timerEl.style.display = "none";
            resendLink.style.display = "inline";
        }
    }, 1000);
}
