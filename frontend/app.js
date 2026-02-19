/**
 * SAS Content Digest — Frontend Logic
 * Handles form validation, API submission, and UI state transitions.
 */

document.addEventListener("DOMContentLoaded", () => {
    const form = document.getElementById("subscribe-form");
    const submitBtn = document.getElementById("submit-btn");
    const btnText = submitBtn.querySelector(".btn-text");
    const btnLoading = submitBtn.querySelector(".btn-loading");
    const registrationCard = document.getElementById("registration-card");
    const successCard = document.getElementById("success-card");

    form.addEventListener("submit", handleSubmit);

    // Real-time email validation
    const emailInput = document.getElementById("email");
    emailInput.addEventListener("blur", () => {
        validateEmail(emailInput.value);
    });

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
                    frequency: frequency,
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

        if (data.interest_summary) {
            const summarySection = document.getElementById("interest-summary");
            const summaryText = document.getElementById("interest-profile-text");
            summaryText.textContent = data.interest_summary;
            summarySection.style.display = "block";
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
