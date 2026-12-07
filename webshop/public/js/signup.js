(function () {
	const log = (msg, data = "") => console.log(`[Signup]: ${msg}`, data);

	// ==========================================
	// HELPER UTILITIES
	// ==========================================
	function qs(selector, root = document) {
		return root.querySelector(selector);
	}

	function qsa(selector, root = document) {
		return Array.from(root.querySelectorAll(selector));
	}

	function safeJsonParse(str, fallback = null) {
		try {
			return JSON.parse(str);
		} catch {
			return fallback;
		}
	}

	function injectSignupStyles() {
		const styleId = "signup-hp-styles";
		if (document.getElementById(styleId)) return;

		const style = document.createElement("style");
		style.id = styleId;
		style.innerHTML = `
			.hp-field {
				opacity: 0 !important;
				position: absolute !important;
				top: -9999px !important;
				left: -9999px !important;
				height: 0 !important;
				width: 0 !important;
				z-index: -1 !important;
				overflow: hidden !important;
			}
		`;
		document.head.appendChild(style);
	}

	function ensureHpField(form) {
		if (!form.querySelector("input[name='company_website']")) {
			log("hp injecting ");
			const hpDiv = document.createElement("div");
			hpDiv.className = "form-group hp-field";
			hpDiv.innerHTML = `<input type="text" name="company_website" tabindex="-1" autocomplete="off" />`;
			form.appendChild(hpDiv);
		}
	}

	// ==========================================
	// CORE SIGNUP LOGIC
	// ==========================================
	function initSignup() {
		log("Initializing module");
		injectSignupStyles();

		let signupStartTime = Date.now();
		let interactions = 0;

		const trackInteraction = () => interactions++;

		function bindTracking() {
			log("Interaction tracking active");
			["mousemove", "keydown", "scroll", "click"].forEach((evt) => {
				document.addEventListener(evt, trackInteraction, { passive: true });
			});
		}

		function unbindTracking() {
			["mousemove", "keydown", "scroll", "click"].forEach((evt) => {
				document.removeEventListener(evt, trackInteraction);
			});
		}

		function getMeta() {
			return {
				duration: signupStartTime ? (Date.now() - signupStartTime) / 1000 : 0,
				interactions
			};
		}

		function handleResponse(r) {
			log("Response received from server:", r);
			const res = r?.message || {};

			if (res.status === "ok" || res.status === "exists") {
				frappe.msgprint({
					title: res.title,
					message: res.message,
					indicator: res.indicator,
					primary_action: {
						label: res.label,
						action() {
							if (res.redirect) window.location.href = res.redirect;
						}
					}
				});

				if (res.status === "ok") {
					const nameInput = qs("#signup_fullname");
					const emailInput = qs("#signup_email");
					if (nameInput) nameInput.value = "";
					if (emailInput) emailInput.value = "";
				}
				return;
			}

			console.warn("Unexpected signup response", res);
			frappe.msgprint({
				title: "Signup blocked",
				message: "Request was rejected because it was malformed.",
				indicator: "orange"
			});
		}

		function handleError(r) {
			log("Error response received:", r);
			let msg = "Something went wrong. Please try again.";

			if (r?.message) {
				msg = r.message;
			} else if (r?._server_messages) {
				const parsed = safeJsonParse(r._server_messages, []);
				msg = parsed
					.map((m) => {
						try {
							return JSON.parse(m).message;
						} catch {
							return "";
						}
					})
					.filter(Boolean)
					.join("\n");
			}

			frappe.msgprint({
				title: "Signup failed",
				message: msg,
				indicator: "red"
			});
		}

		function submitSignup(payload) {
			log("Sending signup payload to Frappe backend:", payload);
			return frappe.call({
				method: "frappe.core.doctype.user.user.sign_up",
				args: payload,
				callback: handleResponse,
				error: handleError
			});
		}

		// Prepare any forms already in DOM
		qsa(".form-signup").forEach(ensureHpField);

		// Global Capture Phase Listener (useCapture = true to execute BEFORE Frappe's built-in listener)
		document.addEventListener(
			"submit",
			function (e) {
				const form = e.target.closest(".form-signup");
				if (!form) return;

				log("Form submission intercepted!");
				e.preventDefault();
				e.stopImmediatePropagation();

				ensureHpField(form);

				const email = (qs("#signup_email", form)?.value || "").trim();
				const firstname = (qs("#signup_firstname", form)?.value || "").trim();
				const lastname = (qs("#signup_lastname", form)?.value || "").trim();
				const language = (qs("#signup_language", form)?.value || frappe.boot.lang || "").trim();
				const hp = (qs("input[name='company_website']", form)?.value || "").trim();

				unbindTracking();

				submitSignup({
					email,
					firstname,
					lastname,
					language,
					hp,
					...getMeta()
				});
			},
			true // capture phase
		);

		bindTracking();
	}

	// Bootstrap Execution
	if (typeof frappe !== "undefined" && frappe.ready) {
		frappe.ready(initSignup);
	} else if (document.readyState === "loading") {
		document.addEventListener("DOMContentLoaded", initSignup);
	} else {
		initSignup();
	}
})();
