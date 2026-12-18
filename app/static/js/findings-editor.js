// Findings editor (partials/_findings_editor.html): add / delete red flags,
// green flags and must-exit criteria. Each finding has a signal; the signal
// field suggests the user's existing signals and accepts any new one. Long
// details are clamped to a few lines and open in full in the detail card.
// The last must-exit rule of a held company can't be deleted (409,
// code 'last_exit_rule'); the Must Exit form then opens in replace mode.
// Must-exit rows have a "Still valid" button that stamps last_reviewed.
// When the page passes exit-watch state, a must-exit row also shows its latest check; while
// the rule alerts it has Decide to sell (records the decision; the sale is recorded later on the
// transaction page) and Hold anyway (or Still holding), which posts to .../hold.
(function () {
    var LONG_TEXT_CHARS = 150;
    var LONG_TEXT_LINES = 3;

    // Clamp a long finding and make it open the detail card
    function markLong(textEl) {
        var text = textEl.textContent;
        if (text.length <= LONG_TEXT_CHARS && text.split('\n').length <= LONG_TEXT_LINES) return;
        textEl.classList.add('is-long', 'detail-trigger');
        textEl.dataset.detailId = textEl.closest('li').dataset.findingId;
        textEl.tabIndex = 0;
        textEl.setAttribute('role', 'button');
        textEl.setAttribute('aria-expanded', 'false');
    }

    function notify(message, type) {
        if (window.showToast) window.showToast(message, type);
    }

    // A login redirect or server error page is HTML, not JSON
    function readJson(r, fallback) {
        var isJson = (r.headers.get('Content-Type') || '').indexOf('application/json') !== -1;
        if (!isJson) {
            throw new Error(r.redirected ? 'Your session expired. Reload the page and sign in.' : fallback);
        }
        return r.json();
    }

    function findingItem(finding) {
        var li = document.createElement('li');
        li.dataset.findingId = finding.id;
        var body = document.createElement('div');
        body.className = 'finding-body';
        var meta = document.createElement('div');
        meta.className = 'finding-meta';
        var signal = document.createElement('span');
        signal.className = 'finding-signal';
        signal.textContent = finding.signal;
        var date = document.createElement('span');
        date.className = 'finding-date';
        date.textContent = finding.date;
        var rowActions = document.createElement('span');
        rowActions.className = 'finding-row-actions';
        meta.append(signal, date, rowActions);
        var text = document.createElement('span');
        text.className = 'finding-text';
        text.textContent = finding.text;
        body.append(meta, text);
        li.append(body);
        markLong(text);
        if (finding.type === 'must_exit') {
            var reviewed = document.createElement('small');
            reviewed.className = 'finding-reviewed text-muted';
            reviewed.hidden = true;
            reviewed.setAttribute('role', 'status');
            reviewed.setAttribute('aria-live', 'polite');
            body.insertBefore(reviewed, text);
            var review = document.createElement('button');
            review.type = 'button';
            review.className = 'finding-review';
            review.title = 'Still valid';
            review.setAttribute('aria-label', 'Mark as still valid');
            review.innerHTML = '<i class="bi bi-check2-circle"></i> Still valid';
            rowActions.append(review);
        }
        var del = document.createElement('button');
        del.type = 'button';
        del.className = 'finding-delete';
        del.title = 'Delete';
        del.setAttribute('aria-label', 'Delete');
        del.innerHTML = '<i class="bi bi-x"></i>';
        rowActions.append(del);
        return li;
    }

    function signalLabel(s) {
        var parts = [];
        if (s.red_flag) parts.push(s.red_flag + ' red');
        if (s.green_flag) parts.push(s.green_flag + ' green');
        if (s.must_exit) parts.push(s.must_exit + ' must exit');
        parts.push(s.companies + (s.companies === 1 ? ' company' : ' companies'));
        return parts.join(' · ');
    }

    function init(grid) {
        var baseUrl = grid.dataset.findingsUrl;
        var datalist = grid.querySelector('#finding-signals');
        var signalsLoaded = false;
        // Stacked sidebars show only the latest few; the link shows the total
        var limit = parseInt(grid.dataset.limit, 10) || 0;
        var totalEl = grid.parentNode.querySelector('.findings-total');

        function addToTotal(delta) {
            if (totalEl) totalEl.textContent = parseInt(totalEl.textContent, 10) + delta;
        }

        grid.querySelectorAll('.finding-text').forEach(markLong);
        grid.querySelectorAll('.finding-exit-summary').forEach(function (summary) {
            if (summary.textContent.length <= LONG_TEXT_CHARS) return;
            summary.classList.add('is-long', 'detail-trigger');
            summary.dataset.detailId = summary.closest('li').dataset.findingId;
            summary.tabIndex = 0;
            summary.setAttribute('role', 'button');
            summary.setAttribute('aria-expanded', 'false');
        });
        if (window.initDetailCard) {
            window.initDetailCard({
                container: grid,
                trigger: '.finding-exit-summary.detail-trigger',
                label: 'Latest check',
                lookup: function (id) {
                    var li = grid.querySelector('li[data-finding-id="' + id + '"]');
                    return li && { text: li.querySelector('.finding-exit-summary').textContent };
                },
                sections: [{ key: 'text', label: 'Summary' }]
            });
            window.initDetailCard({
                container: grid,
                trigger: '.finding-text.detail-trigger',
                label: 'Finding',
                lookup: function (id) {
                    var li = grid.querySelector('li[data-finding-id="' + id + '"]');
                    return li && {
                        signal: li.querySelector('.finding-signal').textContent,
                        text: li.querySelector('.finding-text').textContent
                    };
                },
                sections: [
                    { key: 'signal', label: 'Signal' },
                    { key: 'text', label: 'Details' }
                ]
            });
        }

        // All of the user's signals, loaded once; the browser filters as you type
        function loadSignals() {
            if (signalsLoaded) return;
            signalsLoaded = true;
            fetch(grid.dataset.signalsUrl + '?limit=200')
                .then(function (r) { return readJson(r, 'Could not load signals'); })
                .then(function (data) {
                    datalist.replaceChildren.apply(datalist, (data.signals || []).map(function (s) {
                        var option = document.createElement('option');
                        option.value = s.signal;
                        option.label = signalLabel(s);
                        return option;
                    }));
                })
                .catch(function () { signalsLoaded = false; });
        }

        function rememberSignal(name) {
            var known = Array.prototype.some.call(datalist.options, function (o) { return o.value === name; });
            if (known || name === 'Default') return;
            var option = document.createElement('option');
            option.value = name;
            datalist.appendChild(option);
        }

        function openForm(col) {
            var form = col.querySelector('.finding-add-form');
            form.hidden = false;
            loadSignals();
            form.querySelector('.finding-signal-input').focus();
        }

        function closeForm(form) {
            form.reset();
            form.hidden = true;
            delete form.dataset.replaceId;
            var hint = form.querySelector('.finding-replace-hint');
            hint.textContent = '';
            hint.hidden = true;
        }

        // Swap `li` for a new rule: same form, but it saves to the replace endpoint
        function openReplaceForm(li) {
            var col = li.closest('[data-finding-type]');
            var form = col.querySelector('.finding-add-form');
            form.reset();
            form.dataset.replaceId = li.dataset.findingId;
            var hint = form.querySelector('.finding-replace-hint');
            hint.textContent = 'Replacing: ' + li.querySelector('.finding-text').textContent;
            hint.hidden = false;
            form.querySelector('.finding-signal-input').value =
                li.querySelector('.finding-signal').textContent;
            form.hidden = false;
            loadSignals();
            form.querySelector('.finding-add-input').focus();
        }

        grid.addEventListener('click', function (e) {
            var toggle = e.target.closest('.finding-add-toggle');
            if (toggle) {
                var col = toggle.closest('[data-finding-type]');
                var form = col.querySelector('.finding-add-form');
                if (form.hidden) openForm(col); else closeForm(form);
                return;
            }

            var cancel = e.target.closest('.finding-add-cancel');
            if (cancel) {
                closeForm(cancel.closest('.finding-add-form'));
                return;
            }

            var holdOpen = e.target.closest('.finding-exit-hold-open');
            if (holdOpen) {
                var holdStatus = holdOpen.closest('.finding-exit-status');
                var holdForm = holdStatus.querySelector('.finding-exit-hold-form');
                holdForm.hidden = !holdForm.hidden;
                if (!holdForm.hidden) {
                    closeSellForm(holdStatus.querySelector('.finding-exit-sell-form'));
                    holdForm.querySelector('.finding-exit-reason').focus();
                }
                return;
            }

            var sellOpen = e.target.closest('.finding-exit-sell-open');
            if (sellOpen) {
                var sellStatus = sellOpen.closest('.finding-exit-status');
                var sellForm = sellStatus.querySelector('.finding-exit-sell-form');
                if (!sellForm.hidden) {
                    closeSellForm(sellForm);
                    return;
                }
                var otherHold = sellStatus.querySelector('.finding-exit-hold-form');
                if (otherHold) {
                    otherHold.reset();
                    otherHold.hidden = true;
                }
                sellForm.hidden = false;
                sellOpen.setAttribute('aria-expanded', 'true');
                sellForm.querySelector('.finding-exit-amount-btn[aria-pressed="true"]').focus();
                return;
            }

            var sellCancel = e.target.closest('.finding-exit-sell-cancel');
            if (sellCancel) {
                closeSellForm(sellCancel.closest('.finding-exit-sell-form'));
                return;
            }

            var amount = e.target.closest('.finding-exit-amount-btn');
            if (amount) {
                pickAmount(amount);
                return;
            }

            var holdCancel = e.target.closest('.finding-exit-hold-cancel');
            if (holdCancel) {
                var cancelForm = holdCancel.closest('.finding-exit-hold-form');
                cancelForm.reset();
                cancelForm.hidden = true;
                return;
            }

            var review = e.target.closest('.finding-review');
            if (review) {
                var item = review.closest('li');
                review.disabled = true;
                fetch(baseUrl + '/' + item.dataset.findingId + '/reviewed', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: '{}'
                })
                    .then(function (r) { return readJson(r, 'Could not mark as reviewed'); })
                    .then(function (data) {
                        if (!data.success) throw new Error(data.error || 'Could not mark as reviewed');
                        var label = item.querySelector('.finding-reviewed');
                        label.textContent = 'Reviewed ' + data.reviewed_display;
                        label.hidden = false;
                        review.classList.add('is-done');
                        clearTimeout(review.doneTimer);
                        review.doneTimer = setTimeout(function () { review.classList.remove('is-done'); }, 2000);
                    })
                    .catch(function (err) { notify(err.message, 'error'); })
                    .finally(function () { review.disabled = false; });
                return;
            }

            var del = e.target.closest('.finding-delete');
            if (!del) return;
            var li = del.closest('li');
            if (!confirm('Delete this finding?')) return;
            fetch(baseUrl + '/' + li.dataset.findingId, { method: 'DELETE' })
                .then(function (r) { return readJson(r, 'Could not delete'); })
                .then(function (data) {
                    if (data.code === 'last_exit_rule') {
                        notify(data.error, 'error');
                        openReplaceForm(li);
                        return;
                    }
                    if (!data.success) throw new Error(data.error || 'Could not delete');
                    li.remove();
                    addToTotal(-1);
                })
                .catch(function (err) { notify(err.message, 'error'); });
        });

        grid.addEventListener('keydown', function (e) {
            var openSell = e.target.closest('.finding-exit-sell-form');
            if (openSell && e.key === 'Escape') {
                closeSellForm(openSell);
                return;
            }
            var holdForm = e.target.closest('.finding-exit-hold-form');
            if (holdForm && e.key === 'Escape') {
                holdForm.reset();
                holdForm.hidden = true;
                return;
            }
            var form = e.target.closest('.finding-add-form');
            if (!form) return;
            if (e.key === 'Escape') closeForm(form);
            // Ctrl/Cmd+Enter saves from the details box
            if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) {
                e.preventDefault();
                form.requestSubmit();
            }
        });

        // Decide to sell form: Full exit or Trim (with a %), review date, optional limit and note
        function closeSellForm(form) {
            if (!form || form.hidden) return;
            form.hidden = true;
            var opener = form.closest('.finding-exit-status').querySelector('.finding-exit-sell-open');
            if (opener) opener.setAttribute('aria-expanded', 'false');
        }

        function pickAmount(button) {
            var form = button.closest('.finding-exit-sell-form');
            var full = button.dataset.full === 'true';
            form.querySelectorAll('.finding-exit-amount-btn').forEach(function (b) {
                b.setAttribute('aria-pressed', b === button ? 'true' : 'false');
            });
            var trim = form.querySelector('.finding-exit-trim');
            trim.hidden = full;
            trim.querySelector('input').required = !full;
        }

        function sellLabel(form) {
            var full = form.querySelector('.finding-exit-amount-btn[aria-pressed="true"]').dataset.full === 'true';
            return full ? 'Full exit' : 'Trim ' + Number(form.querySelector('[name="target_pct"]').value) + '%';
        }

        // Decide to sell: save the decision for this rule, then show "Sell pending" with Record a sale
        function submitSell(form) {
            if (!form.reportValidity()) return;
            var status = form.closest('.finding-exit-status');
            var full = form.querySelector('.finding-exit-amount-btn[aria-pressed="true"]').dataset.full === 'true';
            var body = {
                company_id: Number(form.dataset.companyId),
                full_exit: full,
                reason_kind: 'exit_rule',
                rule_id: Number(status.dataset.ruleId),
                review_on: form.querySelector('[name="review_on"]').value,
                limit_price: form.querySelector('[name="limit_price"]').value.trim(),
                reason_note: form.querySelector('[name="reason_note"]').value.trim()
            };
            if (!full) body.target_pct = form.querySelector('[name="target_pct"]').value;
            var button = form.querySelector('button[type="submit"]');
            button.disabled = true;
            fetch(form.dataset.url, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(body)
            })
                .then(function (r) { return readJson(r, 'Could not save'); })
                .then(function (data) {
                    if (!data.success) throw new Error(data.error || data.message || 'Could not save');
                    showSellPending(form, sellLabel(form) + ' decided today');
                    var record = status.querySelector('.finding-exit-selling + .finding-exit-actions a');
                    if (record) record.focus();
                    notify('Decision saved. Record the sale when it happens.', 'success');
                })
                .catch(function (err) { notify(err.message, 'error'); })
                .finally(function () { button.disabled = false; });
        }

        // A decision covers the whole company, so every alerting Must Exit rule of it changes, as the
        // page shows after a reload: "Sell pending" with Record a sale and no second Decide to sell
        // (the server would refuse it). A held rule asked again keeps Still holding; the others
        // become selling and stop alerting, so they lose their buttons.
        function showSellPending(form, summary) {
            var selector = '.finding-exit-status[data-company-id="' + form.dataset.companyId + '"]';
            grid.querySelectorAll(selector).forEach(function (status) {
                markSelling(status, form, summary);
            });
        }

        function markSelling(status, form, summary) {
            var alertActions = status.querySelector('.finding-exit-alert-actions');
            if (!alertActions || status.querySelector('.finding-exit-selling')) return;
            var line = document.createElement('p');
            line.className = 'finding-exit-held finding-exit-selling';
            var label = document.createElement('strong');
            label.textContent = 'Sell pending:';
            line.appendChild(label);
            line.appendChild(document.createTextNode(' ' + summary));
            var links = document.createElement('div');
            links.className = 'finding-exit-actions';
            [[form.dataset.recordUrl, 'Record a sale'], [form.dataset.manageUrl, 'Change or cancel']].forEach(function (link) {
                var a = document.createElement('a');
                a.className = 'action-btn';
                a.href = link[0];
                a.textContent = link[1];
                links.appendChild(a);
            });
            status.insertBefore(line, alertActions);
            status.insertBefore(links, alertActions);
            var sellForm = status.querySelector('.finding-exit-sell-form');
            if (sellForm) sellForm.remove();
            if (status.dataset.response === 'held') {
                var open = alertActions.querySelector('.finding-exit-sell-open, .finding-exit-sell');
                if (open) open.remove();
            } else {
                alertActions.remove();
                var holdForm = status.querySelector('.finding-exit-hold-form');
                if (holdForm) holdForm.remove();
            }
        }

        // Hold anyway / Still holding: save, then replace the buttons with the "Held through" line
        function submitHold(form) {
            var status = form.closest('.finding-exit-status');
            var reason = form.querySelector('.finding-exit-reason').value.trim();
            if (!reason && form.dataset.reasonRequired !== 'false') {
                form.querySelector('.finding-exit-reason').focus();
                return;
            }
            var button = form.querySelector('button[type="submit"]');
            button.disabled = true;
            fetch(baseUrl + '/' + status.dataset.ruleId + '/hold', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ reason: reason })
            })
                .then(function (r) { return readJson(r, 'Could not save'); })
                .then(function (data) {
                    if (!data.success) throw new Error(data.error || 'Could not save');
                    var episode = (data.state && data.state.episode) || {};
                    var held = document.createElement('p');
                    held.className = 'finding-exit-held';
                    held.textContent = 'Held through trigger since ' + data.held_display +
                        (episode.hold_reason ? ': ' + episode.hold_reason : '');
                    var old = status.querySelector('.finding-exit-held:not(.finding-exit-selling)');
                    if (old) old.remove();
                    var alertActions = status.querySelector('.finding-exit-alert-actions');
                    status.insertBefore(held, alertActions);
                    alertActions.remove();
                    var sellForm = status.querySelector('.finding-exit-sell-form');
                    if (sellForm) sellForm.remove();
                    form.remove();
                })
                .catch(function (err) { notify(err.message, 'error'); })
                .finally(function () { button.disabled = false; });
        }

        grid.addEventListener('submit', function (e) {
            var sellForm = e.target.closest('.finding-exit-sell-form');
            if (sellForm) {
                e.preventDefault();
                submitSell(sellForm);
                return;
            }
            var holdForm = e.target.closest('.finding-exit-hold-form');
            if (holdForm) {
                e.preventDefault();
                submitHold(holdForm);
                return;
            }
            var form = e.target.closest('.finding-add-form');
            if (!form) return;
            e.preventDefault();
            var col = form.closest('[data-finding-type]');
            var signal = form.querySelector('.finding-signal-input').value.trim();
            var text = form.querySelector('.finding-add-input').value.trim();
            if (!text) {
                form.querySelector('.finding-add-input').focus();
                return;
            }
            var button = form.querySelector('button[type="submit"]');
            button.disabled = true;
            var replaceId = form.dataset.replaceId;
            var request = replaceId
                ? fetch(baseUrl + '/' + replaceId + '/replace', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ signal: signal, text: text })
                })
                : fetch(baseUrl, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ type: col.dataset.findingType, signal: signal, text: text })
                });
            request
                .then(function (r) { return readJson(r, 'Could not save'); })
                .then(function (data) {
                    if (!data.success) throw new Error(data.error || 'Could not save');
                    var list = col.querySelector('.findings-list');
                    var old = replaceId && list.querySelector('li[data-finding-id="' + replaceId + '"]');
                    if (old) {
                        old.replaceWith(findingItem(data.finding));
                    } else {
                        list.appendChild(findingItem(data.finding));
                        if (limit && list.children.length > limit) list.firstElementChild.remove();
                        if (!replaceId) addToTotal(1);
                    }
                    rememberSignal(data.finding.signal);
                    closeForm(form);
                })
                .catch(function (err) { notify(err.message, 'error'); })
                .finally(function () { button.disabled = false; });
        });
    }

    document.querySelectorAll('.findings-editable[data-findings-url]').forEach(init);
})();
