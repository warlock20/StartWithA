/* The buy plan sizing step (portfolio/templates/buy_plan/_sizing.html).
 * BuyPlan.init(el) wires one sizing block; BuyPlan.payload(el) returns
 * { target | target_pct (+ the *_basis it was worked out from), tranches: [{amount, limit}], review_on }
 * or throws an Error with a
 * message for the user. Numbers accept a comma or a dot for decimals and are sent with a dot.
 * The server checks everything again. Runs once per block. */
(function () {
    'use strict';

    function num(raw) {
        var text = String(raw == null ? '' : raw).trim();
        if (!text) { return null; }
        text = text.indexOf('.') !== -1 ? text.replace(/,/g, '') : text.replace(',', '.');
        var n = Number(text);
        return isFinite(n) ? n : NaN;
    }

    function clean(raw) {
        var n = num(raw);
        return n === null ? '' : (isNaN(n) ? String(raw).trim() : String(n));
    }

    function money(symbol, n) {
        return symbol + Math.round(n).toLocaleString('en-GB');
    }

    // What to buy for the position to weigh pct% of the portfolio after buying: intents.buy.pct_target.
    // Past the cash the app records a deposit for the rest, which grows the portfolio by as much.
    // available: the cash plus what was bought today (it counts for the plan and is already paid).
    // null when it cannot be reached (100% with other holdings).
    function pctTarget(pct, total, held, available) {
        var p = pct / 100, x = p * total - held;
        if (x > available) {
            if (p >= 1) { return null; }
            x = (p * (total - available) - held) / (1 - p);
        }
        return Math.round(x * 100) / 100;
    }

    function basis(el) {
        return { total: Number(el.dataset.portfolio) || 0, cash: Number(el.dataset.cash) || 0,
                 available: Number(el.dataset.available) || 0,
                 held: el.dataset.held === '' ? null : (Number(el.dataset.held) || 0) };
    }

    function init(el) {
        if (!el || el.dataset.bpReady) { return; }
        el.dataset.bpReady = '1';
        var $ = function (sel) { return el.querySelector(sel); };
        var rowsBox = $('[data-bp-rows]');
        var tpl = $('[data-bp-row-tpl]');
        var base = el.dataset.baseSymbol, symbol = el.dataset.symbol;
        var b = basis(el), portfolio = b.total, cash = b.cash, today = b.available - b.cash;
        var held = b.held || 0;  // held before today, part of the portfolio; null in b: no price or cost
        var max = Number(el.dataset.max) || 6;
        var state = { mode: 'amount', price: el.dataset.price ? Number(el.dataset.price) : null };

        function heldPct() {
            return (portfolio > 0 ? held / portfolio * 100 : 0).toFixed(1) + '%';
        }

        function rows() { return Array.prototype.slice.call(rowsBox.querySelectorAll('.bp-tr')); }

        // What to buy. A percentage is the position's weight after buying, so what is held counts
        // towards it; at or above it the target is 0 or less.
        function target() {
            if (state.mode === 'pct') {
                var p = num($('[data-bp-pct]').value);
                if (p === null || isNaN(p) || b.held === null) { return null; }
                var x = pctTarget(p, portfolio, held, b.available);
                return x === null ? NaN : x;
            }
            var t = num($('[data-bp-target]').value);
            return t === null || isNaN(t) ? null : t;
        }

        function addRow(amount, limit) {
            if (rows().length >= max) { return; }
            var frag = tpl.content.cloneNode(true);
            var row = frag.querySelector('.bp-tr');
            row.querySelector('[data-bp-amount]').value = amount || '';
            row.querySelector('[data-bp-limit]').value = limit || '';
            rowsBox.appendChild(frag);
        }

        function render() {
            var list = rows();
            list.forEach(function (row, i) {
                var n = i + 1;
                row.querySelector('[data-bp-seq]').textContent = n;
                row.querySelector('[data-bp-amount]').setAttribute('aria-label', 'Tranche ' + n + ' amount');
                row.querySelector('[data-bp-limit]').setAttribute('aria-label', 'Tranche ' + n + ' max price');
                var remove = row.querySelector('[data-bp-remove]');
                remove.setAttribute('aria-label', 'Remove tranche ' + n);
                remove.disabled = list.length === 1;
                var m = num(row.querySelector('[data-bp-limit]').value);
                var hint = row.querySelector('[data-bp-hint]');
                hint.classList.remove('bp-hint-warn');
                if (m === null) { hint.textContent = 'bought with your next purchase'; }
                else if (isNaN(m) || m <= 0) { hint.textContent = 'not a price'; hint.classList.add('bp-hint-warn'); }
                else if (state.price) {
                    var d = (m / state.price - 1) * 100;
                    if (d >= 0) { hint.textContent = 'at or above today: fills at once'; hint.classList.add('bp-hint-warn'); }
                    else { hint.textContent = Math.abs(d).toFixed(1) + '% below today'; }
                } else { hint.textContent = ''; }
            });
            $('[data-bp-add]').disabled = list.length >= max;
            var t = target();
            var sum = list.reduce(function (a, row) {
                var v = num(row.querySelector('[data-bp-amount]').value);
                return a + (v && !isNaN(v) ? v : 0);
            }, 0);
            var box = $('[data-bp-sum]');
            if (state.mode === 'pct' && b.held === null) {
                box.textContent = 'This holding has no price or cost yet. Enter the target as an amount.';
                box.className = 'bp-sum bp-sum-bad';
            } else if (t !== null && isNaN(t)) {
                box.textContent = 'At 100% every other holding would have to go. Enter a lower percentage.';
                box.className = 'bp-sum bp-sum-bad';
            } else if (t === null) {
                box.textContent = money(base, sum) + ' planned. Enter the target.';
                box.className = 'bp-sum bp-sum-bad';
            } else if (t <= 0) {
                box.textContent = 'You already hold ' + money(base, held) + ', ' + heldPct() +
                    ' of the portfolio: at or above the target.';
                box.className = 'bp-sum bp-sum-bad';
            } else {
                var diff = t - sum;
                box.textContent = money(base, sum) + ' of ' + money(base, t) + ' planned' +
                    (Math.abs(diff) < 1 ? '' : ' · ' + (diff > 0 ? money(base, diff) + ' left to plan' : money(base, -diff) + ' over'));
                box.className = 'bp-sum ' + (Math.abs(diff) < 1 ? 'bp-sum-ok' : 'bp-sum-bad');
            }
            if (state.mode === 'pct') {
                var p = num($('[data-bp-pct]').value);
                var hint = 'of today\u2019s ' + money(base, portfolio) + ' portfolio';
                if (p !== null && !isNaN(p)) { hint = '= ' + money(base, portfolio * p / 100) + ' ' + hint; }
                var ok = t !== null && !isNaN(t) && t > 0;
                if (held > 0) {
                    hint += '. You hold ' + money(base, held) + ' (' + heldPct() + ')' +
                        (ok ? ', so ' + money(base, t) + ' to buy' : '');
                }
                if (ok && today > 0) {
                    hint += '. The ' + money(base, today) + ' bought today counts towards the ' + money(base, t);
                }
                if (ok && t > b.available) {
                    hint += '. That is more than your ' + money(base, cash) + ' cash covers: the rest is' +
                        ' recorded as a deposit, which grows the portfolio, and the amount allows for it';
                }
                $('[data-bp-pct-hint]').textContent = hint;
            }
            el.querySelectorAll('[data-bp-mode]').forEach(function (b) {
                b.setAttribute('aria-pressed', b.dataset.bpMode === state.mode ? 'true' : 'false');
            });
            $('[data-bp-amount-wrap]').hidden = state.mode !== 'amount';
            $('[data-bp-pct-wrap]').hidden = state.mode !== 'pct';
        }

        var start = [];
        try { start = JSON.parse(el.dataset.rows || '[]'); } catch (err) { start = []; }
        if (!start.length) { start = [{ amount: '', limit: '' }]; }
        start.forEach(function (r) { addRow(r.amount, r.limit); });

        el.addEventListener('input', render);
        el.addEventListener('click', function (e) {
            var t = e.target;
            if (t.closest('[data-bp-mode]')) { state.mode = t.closest('[data-bp-mode]').dataset.bpMode; render(); }
            else if (t.closest('[data-bp-remove]')) {
                if (rows().length > 1) { t.closest('.bp-tr').remove(); }
                render();
            } else if (t.closest('[data-bp-add]')) { addRow('', ''); render(); }
            else if (t.closest('[data-bp-all-now]')) {
                var total = target();
                rowsBox.innerHTML = '';
                addRow(total > 0 ? String(Math.round(total * 100) / 100) : '', '');
                render();
            } else if (t.closest('[data-bp-split]')) {
                var all = target(), list = rows(), k = list.length;
                if (!(all > 0)) { return; }
                var part = Math.floor(all / k);
                list.forEach(function (row, i) {
                    row.querySelector('[data-bp-amount]').value =
                        String(i === k - 1 ? Math.round((all - part * (k - 1)) * 100) / 100 : part);
                });
                render();
            }
        });
        render();

        if (!state.price && el.dataset.priceUrl) {
            fetch(el.dataset.priceUrl, { headers: { 'Accept': 'application/json' }, credentials: 'same-origin' })
                .then(function (r) { return r.ok ? r.json() : null; })
                .then(function (m) {
                    if (m && m.currency && m.currency !== el.dataset.currency) {
                        // The quote's own currency beats the guess from the ticker: limits are in it
                        el.dataset.fetchedCurrency = m.currency;
                        symbol = m.currency + ' ';
                        el.querySelectorAll('[data-bp-cur]').forEach(function (c) { c.textContent = m.currency; });
                    } else if (m && m.currency) {
                        el.dataset.fetchedCurrency = m.currency;
                    }
                    if (m && typeof m.price === 'number') {
                        state.price = m.price;
                        $('[data-bp-price]').textContent = symbol + m.price.toFixed(2);
                        render();
                    }
                })
                .catch(function () { /* the hints stay without a price */ });
        }
    }

    function isEmpty(el) {
        var pctMode = !el.querySelector('[data-bp-pct-wrap]').hidden;
        var field = el.querySelector(pctMode ? '[data-bp-pct]' : '[data-bp-target]');
        return !String(field.value || '').trim();
    }

    function payload(el) {
        var $ = function (sel) { return el.querySelector(sel); };
        var pctMode = !$('[data-bp-pct-wrap]').hidden;
        var out = { review_on: $('[data-bp-review]').value, tranches: [] };
        if (el.dataset.fetchedCurrency) { out.limit_currency = el.dataset.fetchedCurrency; }
        if (pctMode) {
            out.target_pct = clean($('[data-bp-pct]').value);
            // The figures the form showed: the server works the target out from these, so a price
            // refresh while the form was open does not reject its tranches
            var shown = basis(el);
            if (shown.held !== null) {
                out.portfolio_basis = String(shown.total);
                out.held_basis = String(shown.held);
                out.cash_basis = String(shown.available);
            }
        }
        else { out.target = clean($('[data-bp-target]').value); }
        if (!(out.target || out.target_pct)) { throw new Error('Enter the target.'); }
        el.querySelectorAll('[data-bp-rows] .bp-tr').forEach(function (row) {
            out.tranches.push({
                amount: clean(row.querySelector('[data-bp-amount]').value),
                limit: clean(row.querySelector('[data-bp-limit]').value),
            });
        });
        if (out.tranches.length === 1 && !out.tranches[0].amount) {
            // One tranche with no amount: the whole target, for a % one what to buy (pct_target)
            var pct = num(out.target_pct), b = basis(el);
            var buy = pct && b.held !== null ? pctTarget(pct, b.total, b.held, b.available) : null;
            out.tranches[0].amount = pctMode ? (buy > 0 ? buy.toFixed(2) : '') : out.target;
        }
        return out;
    }

    window.BuyPlan = { init: init, payload: payload, isEmpty: isEmpty, num: num, clean: clean };
    document.querySelectorAll('[data-bp-sizing]').forEach(init);
})();
