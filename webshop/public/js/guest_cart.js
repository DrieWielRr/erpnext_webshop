// Cart for visitors who are not logged in. It is kept in the browser, the server
// checks and prices it. After login it is sent to the account cart.

frappe.provide("webshop.webshop.guest_cart");

(function () {
	const guest_cart = webshop.webshop.guest_cart;
	const STORAGE_KEY = "webshop_guest_cart";
	const LOCK_KEY = "webshop_guest_cart_syncing";
	const NOTICE_KEY = "webshop_guest_cart_rejected";
	const FAILED_KEY = "webshop_guest_cart_sync_failed";
	const MAX_AGE = 7 * 24 * 60 * 60 * 1000;
	const API = "webshop.webshop.shopping_cart.guest_cart.";

	function load() {
		try {
			const stored = JSON.parse(localStorage.getItem(STORAGE_KEY));
			if (stored && Array.isArray(stored.lines) && Date.now() - stored.saved_at < MAX_AGE) {
				return stored.lines;
			}
		} catch (e) {
			// unreadable: start over
		}
		return [];
	}

	function save(lines) {
		if (!lines.length) {
			localStorage.removeItem(STORAGE_KEY);
			return;
		}

		localStorage.setItem(STORAGE_KEY, JSON.stringify({
			saved_at: Date.now(),
			// prices are never kept, the server decides them
			lines: lines.map(line => ({
				item_code: line.item_code,
				configuration: line.configuration,
				qty: line.qty,
				additional_notes: line.additional_notes
			}))
		}));
	}

	function line_key(item_code, configuration) {
		return item_code + "|" + (configuration || []).map(c => `${c.id}=${c.value}`).join("|");
	}

	function show_rejected(rejected) {
		if (!rejected || !rejected.length) return;

		const rows = rejected.map(r => {
			const name = r.route ? `<a href="/${encodeURI(r.route)}">${r.name}</a>` : r.name;
			return `<li>${name}: ${r.reason}</li>`;
		});

		frappe.msgprint({
			title: __("Not added to your cart"),
			message: `<ul>${rows.join("")}</ul>`,
			indicator: "orange"
		});
	}

	function check(lines, options) {
		return frappe.call({
			type: "POST",
			method: API + "check_guest_cart",
			args: { lines: JSON.stringify(lines) },
			btn: options.btn,
			callback: options.callback,
			always: options.always
		});
	}

	function render(result) {
		if (window.location.pathname !== "/cart") return;

		$(".cart-items").html(result.items);
		$(".cart-tax-items").html(result.total);
	}

	Object.assign(guest_cart, {
		active() {
			return frappe.session.user === "Guest" && $("[data-guest-cart='1']").length > 0;
		},

		lines_for(item_code) {
			return load().filter(line => line.item_code === item_code);
		},

		count() {
			return load().reduce((total, line) => total + (parseFloat(line.qty) || 0), 0);
		},

		// same options and callbacks as shopping_cart.update_cart
		update(opts) {
			let configuration = opts.configuration || [];
			if (typeof configuration === "string") {
				configuration = JSON.parse(configuration || "[]");
			}
			configuration = configuration.map(c => ({ id: c.id, attribute: c.attribute, value: c.value }));

			const lines = load();
			const key = line_key(opts.item_code, configuration);
			let index = lines.findIndex(line => line_key(line.item_code, line.configuration) === key);
			const existed = index >= 0;
			const is_add = !!Number(opts.is_add_to_cart);
			const qty = parseFloat(opts.qty) || 0;

			if (qty === 0 && !is_add) {
				if (existed) lines.splice(index, 1);
				index = -1;
			} else if (existed) {
				lines[index].qty = is_add ? Number(lines[index].qty) + 1 : qty;
				if (opts.additional_notes !== undefined) {
					lines[index].additional_notes = opts.additional_notes;
				}
			} else {
				index = lines.push({
					item_code: opts.item_code,
					configuration,
					qty: qty || 1,
					additional_notes: opts.additional_notes || ""
				}) - 1;
			}

			return check(lines, {
				callback(r) {
					const result = r.message;
					const refused = result.rejected.some(x => x.ref === index);

					// a refused change to a line that was fine before keeps the old line
					const kept = result.lines.slice();
					const before = refused && existed
						&& load().find(l => line_key(l.item_code, l.configuration) === key);
					if (before) kept.splice(index, 0, before);
					save(kept);

					webshop.webshop.shopping_cart.set_cart_count(true);
					show_rejected(result.rejected);
					if (before) {
						// draw the cart again, including the unchanged line
						guest_cart.show();
					} else {
						render(result);
					}

					const mine = result.lines.find(line => line.refs.includes(index));
					if (mine && mine.min_message && existed && !is_add) {
						frappe.msgprint({ title: __("Minimum quantity"), message: mine.min_message });
					}

					if (!refused && opts.callback) {
						opts.callback({ message: result });
					}
				},
				btn: opts.btn,
				always: opts.always
			});
		},

		show() {
			const lines = load();
			if (!lines.length) {
				webshop.webshop.shopping_cart.set_cart_count();
				return;
			}

			check(lines, {
				callback(r) {
					save(r.message.lines);
					webshop.webshop.shopping_cart.set_cart_count();
					render(r.message);
					show_rejected(r.message.rejected);
				}
			});
		},

		// after login: move the browser cart to the account
		sync() {
			const lines = load();
			if (!lines.length) return;

			// never pull the visitor away from signing in
			if (["/login", "/update-password"].includes(window.location.pathname)) return;

			if (window.location.pathname !== "/cart") {
				// after a failure only retry when the customer opens the cart
				if (!sessionStorage.getItem(FAILED_KEY)) window.location.href = "/cart";
				return;
			}

			// another tab is already doing this
			if (Date.now() - Number(localStorage.getItem(LOCK_KEY) || 0) < 60000) return;
			localStorage.setItem(LOCK_KEY, String(Date.now()));

			const $overlay = $(`
				<div style="position:fixed;inset:0;z-index:1050;display:flex;flex-direction:column;
					align-items:center;justify-content:center;background:rgba(255,255,255,.95)">
					<div class="spinner-border text-primary mb-3" role="status"></div>
					<h4></h4>
				</div>`).appendTo("body");
			$overlay.find("h4").text(__("Updating Cart.."));

			frappe.call({
				type: "POST",
				method: API + "sync_guest_cart",
				args: { lines: JSON.stringify(lines) },
				callback(r) {
					save([]);
					sessionStorage.removeItem(FAILED_KEY);
					sessionStorage.setItem(NOTICE_KEY, JSON.stringify(r.message.rejected));
					localStorage.removeItem(LOCK_KEY);
					window.location.reload();
				},
				// frappe runs this before callback, also when the request succeeded
				always(r) {
					if (r && r.message) return;
					// keep the browser cart for a next attempt
					localStorage.removeItem(LOCK_KEY);
					sessionStorage.setItem(FAILED_KEY, "1");
					$overlay.remove();
					frappe.msgprint({
						title: __("Cart not updated"),
						message: __("Your items are still saved. Open the cart again to retry."),
						indicator: "red"
					});
				}
			});
		}
	});

	frappe.ready(() => {
		if (!$("[data-guest-cart='1']").length) return;

		if (frappe.session.user === "Guest") {
			webshop.webshop.shopping_cart.set_cart_count();
			if (window.location.pathname === "/cart") guest_cart.show();
			return;
		}

		const notice = sessionStorage.getItem(NOTICE_KEY);
		if (notice) {
			sessionStorage.removeItem(NOTICE_KEY);
			show_rejected(JSON.parse(notice));
		}

		guest_cart.sync();
	});
})();
