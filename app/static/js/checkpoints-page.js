// Checkpoints page (portfolio/checkpoint_reminders.html): resolve a checkpoint
// (Met / Not met), Hold anyway, Still valid, Sell pending (Decide to sell, Change, Still
// selling, Cancel decision, Keep it a trim), the tab URL sync and the "positions with no
// issues" toggle. Every successful action reloads the page so the server
// stays the single source of truth for what needs action.
(function () {
    var root = document.querySelector('.checkpoints-page');
    if (!root) return;

    function notify(message) {
        if (window.showToast) window.showToast(message, 'error');
    }

    // A login redirect or server error page is HTML, not JSON
    function readJson(r) {
        var isJson = (r.headers.get('Content-Type') || '').indexOf('application/json') !== -1;
        if (!isJson) {
            throw new Error(r.redirected ? 'Your session expired. Reload the page and sign in.' : 'Something went wrong. Try again.');
        }
        return r.json();
    }

    function postJson(url, body) {
        return fetch(url, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
        }).then(readJson).then(function (data) {
            if (!data || data.success === false) {
                throw new Error((data && data.error) || 'Something went wrong. Try again.');
            }
            return data;
        });
    }

    // Run the request(s); reload on success, toast and re-enable on failure
    function act(buttons, request) {
        buttons.forEach(function (b) { b.disabled = true; });
        return request().then(function () {
            window.location.reload();
        }).catch(function (err) {
            notify(err && err.message ? err.message : 'Something went wrong. Try again.');
            buttons.forEach(function (b) { b.disabled = false; });
        });
    }

    // Re-post every rule; reload if any succeeded (re-stamping is harmless)
    function stillValid(button) {
        button.disabled = true;
        var urls;
        try {
            urls = JSON.parse(button.dataset.reviewUrls || '[]');
        } catch (err) {
            notify('Something went wrong. Try again.');
            button.disabled = false;
            return;
        }
        Promise.allSettled(urls.map(function (u) { return postJson(u, {}); })).then(function (results) {
            var failed = results.filter(function (r) { return r.status === 'rejected'; });
            if (failed.length < results.length || !results.length) {
                window.location.reload();
                return;
            }
            notify(failed[0].reason && failed[0].reason.message ? failed[0].reason.message : 'Something went wrong. Try again.');
            button.disabled = false;
        });
    }

    function closeHold(form) {
        form.hidden = true;
        form.reset();
        var opener = root.querySelector('.cp-hold-open[aria-controls="' + form.id + '"]');
        if (opener) {
            opener.setAttribute('aria-expanded', 'false');
            opener.focus();
        }
    }

    function openHold(button) {
        var form = document.getElementById(button.getAttribute('aria-controls'));
        if (!form) return;
        var open = form.hidden;
        form.hidden = !open;
        button.setAttribute('aria-expanded', open ? 'true' : 'false');
        if (open) form.querySelector('.cp-hold-reason').focus();
    }

    // Sell pending forms: one opener button per form (aria-controls), forms post JSON
    function closeSell(form) {
        form.hidden = true;
        var opener = root.querySelector('.cp-sell-open[aria-controls="' + form.id + '"]');
        if (opener) {
            opener.setAttribute('aria-expanded', 'false');
            opener.focus();
        }
    }

    function openSell(button) {
        var form = document.getElementById(button.getAttribute('aria-controls'));
        if (!form) return;
        var open = form.hidden;
        form.hidden = !open;
        button.setAttribute('aria-expanded', open ? 'true' : 'false');
        if (open) {
            var first = form.querySelector('textarea, select, input:not([type="hidden"])');
            if (first) first.focus();
        }
    }

    function addDays(iso, days) {
        var d = new Date(iso + 'T00:00:00Z');
        d.setUTCDate(d.getUTCDate() + days);
        return d.toISOString().slice(0, 10);
    }

    function jsonData(el, key) {
        try { return JSON.parse(el.dataset[key] || '{}'); } catch (err) { return {}; }
    }

    // A new blocker sets the default review date (lock-up and tax: the user enters it)
    function blockerChanged(form, select) {
        var days = jsonData(form, 'reviewDays')[select.value];
        var review = form.querySelector('[name="review_on"]');
        if (review) review.value = days ? addDays(form.dataset.today, days) : '';
        var help = form.querySelector('.cp-review-help');
        if (help) help.textContent = jsonData(form, 'reviewHelp')[select.value] || '';
    }

    // Backdated decision: prefill the closing price of that day, when the lookup finds one
    function decidedOnChanged(form, input) {
        var price = form.querySelector('[name="decided_price"]');
        var help = form.querySelector('.cp-price-help');
        if (!price) return;
        if (input.value === form.dataset.today) {
            price.value = form.dataset.todayPrice || '';
            if (help) help.textContent = 'Today\u2019s price. Change it if you decided at another price.';
            return;
        }
        if (!input.value || !form.dataset.ticker) return;
        var url = form.dataset.priceUrl + '?ticker=' + encodeURIComponent(form.dataset.ticker) + '&date=' + encodeURIComponent(input.value);
        fetch(url).then(readJson).then(function (data) {
            if (data && data.price) {
                price.value = Number(data.price).toFixed(2);
                if (help) help.textContent = 'Closing price on that day. Change it if you decided at another price.';
            } else if (help) {
                help.textContent = 'No price found for that day. Enter it if you know it.';
            }
        }).catch(function () {
            if (help) help.textContent = 'No price found for that day. Enter it if you know it.';
        });
    }

    // Change form: selling less than decided needs a reason
    function updateChangeReason(form) {
        var box = form.querySelector('.cp-change-reason');
        if (!box) return;
        var full = form.querySelector('[name="full_exit"]').value === 'true';
        var pct = Number((form.querySelector('[name="target_pct"]') || {}).value || 0);
        var oldFull = form.dataset.oldFull === 'true';
        var oldPct = Number(form.dataset.oldPct || 0);
        box.hidden = full || !(oldFull || pct < oldPct);
    }

    function pickAmount(button) {
        var form = button.closest('.cp-sell-form');
        var full = button.dataset.full === 'true';
        form.querySelector('[name="full_exit"]').value = full ? 'true' : 'false';
        form.querySelectorAll('.cp-amount-btn').forEach(function (b) {
            b.setAttribute('aria-pressed', b === button ? 'true' : 'false');
        });
        var pct = form.querySelector('.cp-trim-pct');
        if (pct) pct.hidden = full;
        updateChangeReason(form);
    }

    // The form's named fields as JSON; the Why select carries exit_rule:<id> or checkpoint:<id>
    function sellBody(form) {
        var body = {};
        Array.prototype.forEach.call(form.elements, function (el) {
            if (!el.name || el.disabled) return;
            if (el.closest('[hidden]') && el.closest('[hidden]') !== form) return;
            body[el.name] = el.value.trim();
        });
        if ('full_exit' in body) body.full_exit = body.full_exit === 'true';
        if (body.full_exit) delete body.target_pct;
        if ('company_id' in body) body.company_id = Number(body.company_id);
        if ('reason' in body && form.classList.contains('cp-sell-decide')) {
            var parts = body.reason.split(':');
            body.reason_kind = parts[0];
            if (parts[0] === 'exit_rule' && parts[1]) body.rule_id = Number(parts[1]);
            if (parts[0] === 'checkpoint' && parts[1]) body.checkpoint_id = Number(parts[1]);
            delete body.reason;
        }
        return body;
    }

    function submitSell(form) {
        if (!form.reportValidity()) return;
        var controls = Array.prototype.slice.call(form.querySelectorAll('button'));
        act(controls, function () { return postJson(form.dataset.url, sellBody(form)); });
    }

    function toggleHealthy(button) {
        var panel = document.getElementById(button.getAttribute('aria-controls'));
        if (!panel) return;
        if (!button.dataset.showLabel) button.dataset.showLabel = button.textContent.trim();
        var show = panel.hidden;
        panel.hidden = !show;
        button.setAttribute('aria-expanded', show ? 'true' : 'false');
        button.textContent = show ? 'Hide positions with no issues' : button.dataset.showLabel;
    }

    root.addEventListener('click', function (e) {
        var status = e.target.closest('.cp-status-btn');
        if (status) {
            var siblings = Array.prototype.filter.call(root.querySelectorAll('.cp-status-btn'), function (b) {
                return b.dataset.statusUrl === status.dataset.statusUrl;
            });
            act(siblings, function () {
                return postJson(status.dataset.statusUrl, { status: status.dataset.status });
            });
            return;
        }
        var still = e.target.closest('.cp-still-valid');
        if (still) {
            stillValid(still);
            return;
        }
        var hold = e.target.closest('.cp-hold-open');
        if (hold) { openHold(hold); return; }
        var cancel = e.target.closest('.cp-hold-cancel');
        if (cancel) { closeHold(cancel.closest('.cp-hold-form')); return; }
        var sellOpen = e.target.closest('.cp-sell-open');
        if (sellOpen) { openSell(sellOpen); return; }
        var sellClose = e.target.closest('.cp-sell-close');
        if (sellClose) { closeSell(sellClose.closest('.cp-sell-form')); return; }
        var amount = e.target.closest('.cp-amount-btn');
        if (amount) { pickAmount(amount); return; }
        var keepTrim = e.target.closest('.cp-keep-trim');
        if (keepTrim) {
            act([keepTrim], function () { return postJson(keepTrim.dataset.url, {}); });
            return;
        }
        var healthy = e.target.closest('.cp-healthy-toggle');
        if (healthy) toggleHealthy(healthy);
    });

    root.addEventListener('change', function (e) {
        var form = e.target.closest('.cp-sell-form');
        if (!form) return;
        if (e.target.name === 'blocker') blockerChanged(form, e.target);
        else if (e.target.name === 'decided_on') decidedOnChanged(form, e.target);
        else if (e.target.name === 'target_pct') updateChangeReason(form);
    });

    root.addEventListener('submit', function (e) {
        var sell = e.target.closest('.cp-sell-form');
        if (sell) {
            e.preventDefault();
            submitSell(sell);
            return;
        }
        var form = e.target.closest('.cp-hold-form');
        if (!form) return;
        e.preventDefault();
        var textarea = form.querySelector('.cp-hold-reason');
        var reason = textarea.value.trim();
        if (!reason && form.dataset.reasonRequired === 'true') {
            textarea.focus();
            return;
        }
        var controls = Array.prototype.slice.call(form.querySelectorAll('button'));
        act(controls, function () {
            return postJson(form.dataset.holdUrl, { reason: reason });
        });
    });

    // Keep the chosen tab in the URL so a reload or a shared link lands on it
    root.addEventListener('shown.bs.tab', function (e) {
        var tab = e.target.dataset.tab;
        if (!tab) return;
        var params = new URLSearchParams(window.location.search);
        params.set('tab', tab);
        window.history.replaceState(null, '', window.location.pathname + '?' + params.toString() + (window.location.hash || ''));
    });

    root.addEventListener('keydown', function (e) {
        if (e.key !== 'Escape') return;
        var sell = e.target.closest('.cp-sell-form');
        if (sell) { closeSell(sell); return; }
        var form = e.target.closest('.cp-hold-form');
        if (form) closeHold(form);
    });
})();
