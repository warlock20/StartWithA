# StartWithA
# Copyright (C) 2024-2026 Kiran Mathews
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.

import os
import tempfile
from decimal import Decimal, InvalidOperation
import json
import logging
from flask import request, render_template, redirect, url_for, flash, jsonify, current_app
from flask_login import login_required, current_user
from sqlalchemy.orm import joinedload

from app.portfolio import portfolio_bp
from app.models import (
                        Company, CorporateAction, Transaction, PortfolioPosition,
                        JournalEntry, ResearchProject, ResearchOutcome, update_portfolio_position)
from app import db
from app.models.portfolio import CORPORATE_LEG_LABELS
from app.services.background_tasks import BackgroundTaskService
from app.services.currency_service import CurrencyService, ExchangeRateUnavailable
from app.services.transaction_service import (
    UNKNOWN_CURRENCY_MESSAGE, TransactionService, corporate_action_guard_error,
)
from app.services.cash_service import CashService
from app.services.decision_journals import current_opening_decision, inherited_thesis
from app.services.findings import MUST_EXIT
from app.features import user_has_feature
from app.services.intents import buy as buy_intents
from app.services.intents import sell as sell_intents
from app.services.corporate_action_display import row_fields as corporate_row_fields
from app.services.outcome_tracking import bump_insights_version, safe_sync_outcomes
from app.utils.blocknote_utils import blocknote_preview
from app.utils.time_utils import now_utc, parse_date_to_date_object

logger = logging.getLogger(__name__)

# The top-up form's read-only "Current thesis" preview, in characters
THESIS_PREVIEW_CHARS = 400


@portfolio_bp.route('/transactions')
@login_required
def transactions():
    """View all transactions with client-side filtering"""
    # Load all transactions with company eager loading
    all_transactions = Transaction.query.filter_by(
        user_id=current_user.id
    ).options(
        joinedload(Transaction.company)
    ).order_by(Transaction.date.desc()).all()

    # Get user currency settings
    currency_symbol = CurrencyService.get_currency_symbol(current_user.base_currency)

    # Serialize for Tabulator
    rows = [{
        'id': txn.id,
        'date': txn.date.strftime('%Y-%m-%d'),
        'type': txn.type,
        'ticker': txn.company.ticker_symbol if txn.company else '---',
        'company_name': txn.company.name if txn.company else ('Deposit' if txn.type == 'DEPOSIT' else 'Withdrawal' if txn.type == 'WITHDRAWAL' else '---'),
        'company_id': txn.company_id,
        'shares': float(txn.quantity) if txn.quantity else 0,
        'price': float(txn.price_per_share) if txn.price_per_share else 0,
        'fees': float(txn.fees) if txn.fees else 0,
        'total': float(txn.cash_amount or 0) if txn.type in ('DEPOSIT', 'WITHDRAWAL') else (float(txn.total_value) if txn.total_value else 0),
        'currency_symbol': CurrencyService.get_currency_symbol(txn.currency or current_user.base_currency),
        'notes': txn.notes or '',
        'bought_without_research': bool(txn.bought_without_research),
        'edit_url': url_for('portfolio.edit_transaction', transaction_id=txn.id),
        'delete_url': url_for('portfolio.delete_transaction', transaction_id=txn.id),
    } for txn in all_transactions]
    for row, txn in zip(rows, all_transactions):
        row.update(corporate_row_fields(txn, current_user.base_currency))
    transactions_json = json.dumps(rows)

    return render_template('transactions.html',
                          transactions=all_transactions,
                          transactions_json=transactions_json,
                          currency_symbol=currency_symbol)


@portfolio_bp.route('/transactions/import', methods=['POST'])
@login_required
def import_transactions():
    if 'file' not in request.files:
        flash('No file part', 'error')
        return redirect(url_for('portfolio.dashboard'))

    file = request.files['file']

    if file.filename == '':
        flash('No selected file', 'error')
        return redirect(url_for('portfolio.dashboard'))

    original_filename = file.filename
    if not original_filename.lower().endswith(('.csv', '.xls', '.xlsx')):
        flash('Unsupported file format. Use CSV or Excel.', 'error')
        return redirect(url_for('portfolio.dashboard'))

    tmp_path = None
    try:
        suffix = os.path.splitext(original_filename)[1]
        upload_dir = os.path.join(current_app.config['UPLOAD_FOLDER'], 'imports')
        os.makedirs(upload_dir, exist_ok=True)

        with tempfile.NamedTemporaryFile(dir=upload_dir, suffix=suffix, delete=False) as tmp:
            file.save(tmp.name)
            tmp_path = tmp.name

        task_id = BackgroundTaskService.start_portfolio_import(
            user_id=current_user.id,
            file_path=tmp_path
        )

        return redirect(url_for('portfolio.import_loading', task_id=task_id))

    except Exception:
        current_app.logger.exception('Failed to start import')
        if tmp_path and os.path.exists(tmp_path):
            os.unlink(tmp_path)
        flash("Failed to start import. Please try again.", "error")
        return redirect(url_for('portfolio.dashboard'))


@portfolio_bp.route('/import/loading/<task_id>')
@login_required
def import_loading(task_id):
    """Show loading page while import runs in background."""
    return render_template('import_loading.html', task_id=task_id)


@portfolio_bp.route('/import/complete/<task_id>')
@login_required
def import_complete(task_id):
    """Flash the import result and redirect to dashboard."""
    task_status = BackgroundTaskService.get_task_status(task_id, current_user.id)
    if task_status and task_status['status'] == 'completed':
        result = task_status.get('result', {})
        msg = result.get('message', 'Import completed!') if result else 'Import completed!'
        flash(msg, 'success')
    elif task_status and task_status['status'] == 'failed':
        flash(f"Import failed: {task_status.get('error', 'Unknown error')}", 'error')
    return redirect(url_for('portfolio.dashboard'))


@portfolio_bp.route('/import/status/<task_id>')
@login_required
def import_status(task_id):
    """Check the status of a running import task. Returns JSON for AJAX polling."""
    task = BackgroundTaskService.owned_task(task_id, current_user.id)
    if not task:
        return jsonify({'state': 'NOT_FOUND', 'current': 0, 'total': 100, 'status': 'Task not found'})

    result = BackgroundTaskService.stored_result(task) or {}
    response = BackgroundTaskService.legacy_poll_payload(task, {
        'pending': 'Import queued, waiting to start...',
        'running': 'Importing transactions and fetching company data...',
        'completed': result.get('message', 'Import completed!'),
        'failed': 'Import failed',
    })
    if task.status == 'completed':
        response['result'] = result
    return jsonify(response)


@portfolio_bp.route('/transactions/reset', methods=['POST'])
@login_required
def reset_portfolio():
    """
    DANGER: Deletes ALL transactions and portfolio positions for the current user.
    This cannot be undone.
    """
    try:
        # 1. Delete all Portfolio Positions (Derived data)
        num_positions = db.session.query(PortfolioPosition).filter_by(
            user_id=current_user.id
        ).delete()
        
        # 2. Delete all Transactions (Source data)
        num_transactions = db.session.query(Transaction).filter_by(
            user_id=current_user.id
        ).delete()

        # Corporate actions go with their legs (already deleted above)
        db.session.query(CorporateAction).filter_by(user_id=current_user.id).delete()

        # 3. Delete the user's research outcomes (derived from transactions)
        db.session.query(ResearchOutcome).filter_by(user_id=current_user.id).delete()
        bump_insights_version(current_user.id)

        # 4. Reset cash balance
        current_user.cash_balance = 0
        current_user.cash_setup_complete = False

        db.session.commit()

        flash(f"Portfolio reset complete. Deleted {num_transactions} transactions and {num_positions} positions.", "success")
        
    except Exception:
        current_app.logger.exception('Error resetting portfolio')
        db.session.rollback()
        flash("Error resetting portfolio. Please try again.", "error")
        
    return redirect(url_for('portfolio.dashboard'))


@portfolio_bp.route('/debug/force-resync', methods=['GET', 'POST'])
@login_required
def force_resync():
    """
    Debug Tool: Forces a recalculation of all portfolio positions
    using existing transactions.
    """
    try:
        # 1. Get all company IDs that have transactions for this user
        company_ids = db.session.query(Transaction.company_id).filter(
            Transaction.user_id == current_user.id,
            Transaction.company_id.isnot(None),
        ).distinct().all()
        company_ids = [c[0] for c in company_ids]  # Flatten list of tuples
        
        if not company_ids:
            flash("No transactions found to sync.", "warning")
            return redirect(url_for('portfolio.dashboard'))

        # 2. Force Recalculate Positions
        recalculated = 0
        for comp_id in company_ids:
            # FIX: Fetch the actual latest transaction from the DB
            # This ensures the object is attached to the session correctly
            latest_txn = Transaction.query.filter_by(
                user_id=current_user.id, 
                company_id=comp_id
            ).order_by(Transaction.date.desc()).first()
            
            if latest_txn:
                # Pass the real transaction object
                update_portfolio_position(latest_txn)
                safe_sync_outcomes(current_user.id, comp_id)
                recalculated += 1
            
        # Commit all position updates
        db.session.commit()

        # Recalculate cash balance
        CashService.recalculate_cash_balance(current_user.id)

        flash(f"Resync Complete: Recalculated positions for {recalculated} companies based on {len(company_ids)} transaction sets.", "success")
            
    except Exception as e:
        current_app.logger.exception('Debug failed')
        db.session.rollback()
        # Log the full error for debugging
        print(f"Resync Error: {str(e)}") 
        flash("Debug failed. Please try again.", 'error')
        
    return redirect(url_for('portfolio.dashboard'))

PRESELECTABLE_TYPES = ('BUY', 'SELL', 'DIVIDEND', 'DEPOSIT', 'WITHDRAWAL')


def _preselected_type():
    """The ?type= query value when it is a valid transaction type, else None."""
    value = request.args.get('type', '').upper()
    return value if value in PRESELECTABLE_TYPES else None


def _add_transaction_context():
    """
    Build the template context for the add-transaction form.

    Shared by the initial GET and the re-render that follows a validation
    warning, so the form behaves identically on both paths. Previously the
    re-render passed only `companies`, which silently disabled the
    add-to-position UI after a warning.
    """
    companies = Company.query.filter_by(
        user_id=current_user.id
    ).order_by(Company.name).all()

    # A PortfolioPosition row survives a full exit, so its mere existence means
    # the user held the company at some point. Only the shares differ.
    existing_positions = {}
    held_company_ids = set()
    positions = PortfolioPosition.query.filter_by(user_id=current_user.id).all()
    for pos in positions:
        held_company_ids.add(pos.company_id)
        if pos.total_shares > 0:
            existing_positions[pos.company_id] = {
                'shares': pos.total_shares,
                'avg_cost': float(pos.average_cost_basis) if pos.average_cost_basis else 0,
                'ticker': pos.company.ticker_symbol
            }

    # The currency each company's form starts with: the latest BUY or SELL's, else the ticker's
    traded = {}
    for company_id, currency in (db.session.query(Transaction.company_id, Transaction.currency)
                                 .filter(Transaction.user_id == current_user.id,
                                         Transaction.type.in_(('BUY', 'SELL')),
                                         Transaction.currency.isnot(None))
                                 .order_by(Transaction.date, Transaction.id)):
        traded[company_id] = currency
    company_currencies = {
        c.id: {'currency': traded[c.id], 'source': 'trades'} if c.id in traded else
              {'currency': CurrencyService.detect_currency_from_ticker(c.ticker_symbol), 'source': 'ticker'}
        for c in companies
    }

    # Check which companies have research
    companies_with_research = set()
    research_projects = ResearchProject.query.filter_by(user_id=current_user.id).all()
    for rp in research_projects:
        companies_with_research.add(rp.company_id)

    # The user's live must-exit rules per company, for the buy form's exit plan
    exit_rules_by_company = {}
    rules = JournalEntry.query.filter(
        JournalEntry.user_id == current_user.id,
        JournalEntry.entry_type == MUST_EXIT,
        JournalEntry.is_archived.is_(False),
        JournalEntry.company_id.isnot(None),
    ).order_by(JournalEntry.id).all()
    for rule in rules:
        exit_rules_by_company.setdefault(rule.company_id, []).append(
            {'signal': rule.title, 'text': rule.content})

    # The thesis a top-up would copy, as plain text, shown read-only on a top-up.
    # Only held companies can be topped up, so only they are looked up.
    current_theses = {}
    for company_id in existing_positions:
        thesis = inherited_thesis(current_user.id, company_id,
                                  current_opening_decision(current_user.id, company_id))
        if thesis:
            # blocknote_preview adds '...' when it cuts, so leave room for it
            current_theses[company_id] = blocknote_preview(
                thesis, max_length=THESIS_PREVIEW_CHARS - 3)

    return {
        'companies': companies,
        'exit_rules_by_company': exit_rules_by_company,
        'current_theses': current_theses,
        'existing_positions': existing_positions,
        # Dividends need a company held at some point; sells need shares now.
        'held_company_ids': held_company_ids,
        'owned_company_ids': set(existing_positions.keys()),
        'companies_with_research': companies_with_research,
        'preselected_company_id': request.args.get('company_id', type=int),
        'preselected_type': _preselected_type(),
        'user_currency': current_user.base_currency,
        'currency_symbol': CurrencyService.get_currency_symbol(current_user.base_currency),
        'currency_options': CurrencyService.currency_options(),
        'currency_symbols': CurrencyService.CURRENCY_SYMBOLS,
        'company_currencies': company_currencies,
        # Live sell decisions: a note on a SELL, a warning on a BUY
        'sell_intent_notes': sell_intents.transaction_notes(current_user.id),
        # Live buy plans: which tranche a BUY fills and whether it is within plan; a warning on a SELL
        'buy_plan_notes': (buy_intents.transaction_notes(current_user.id, now_utc().date())
                           if user_has_feature(current_user, 'portfolio_intelligence') else {}),
    }


@portfolio_bp.route('/transaction/new', methods=['GET', 'POST'])
@portfolio_bp.route('/transaction/add', methods=['GET', 'POST'])
@login_required
def add_transaction():
    """Add a new transaction using TransactionService"""
    warnings = []

    if request.method == 'POST':
        # Use TransactionService for all business logic
        result = TransactionService.create_transaction(
            user_id=current_user.id,
            form_data=request.form,
            user_base_currency=current_user.base_currency
        )

        if result.success:
            flash(result.message, 'success')
            for warning in result.warnings:
                flash(warning, 'info')

            # Redirect based on transaction type
            if 'sell_postmortem' in result.redirect_url:
                flash('Please complete a post-mortem analysis for this sale', 'info')
            elif result.redirect_url == 'portfolio.add_thesis_version':
                flash('Record what changed in a new thesis version', 'info')

            return redirect(url_for(result.redirect_url, **result.redirect_kwargs))
        else:
            flash(result.error, 'error')
            # Re-render the form so nothing typed is lost
            return render_template('add_transaction.html',
                                  warnings=result.warnings,
                                  # Show the decision-journal section when the gate asks for it, or when
                                  # the posted form carried it, so a thesis typed there survives a failure
                                  show_warning=result.decision_journal_required or 'non_research_source' in request.form,
                                  form_data=request.form,
                                  **_add_transaction_context())

    # GET request - show form
    return render_template('add_transaction.html',
                          warnings=warnings,
                          show_warning=False,
                          form_data=None,
                          **_add_transaction_context())


def _edit_rate(transaction, currency, new_date):
    """The rate for an edited transaction: the one it was recorded with while its date and currency
    stay the same, else that day's rate (strict: raises ExchangeRateUnavailable)."""
    if (transaction.exchange_rate is not None and new_date == transaction.date
            and currency == transaction.currency):
        return Decimal(str(transaction.exchange_rate))
    return CurrencyService.get_exchange_rate(
        from_currency=currency, to_currency=current_user.base_currency, rate_date=new_date, strict=True)


def _redirect_to_action(transaction):
    """A corporate-action leg is changed or removed through its action, never alone."""
    flash('This is part of a corporate action; edit or delete the action as a whole.', 'info')
    return redirect(url_for('portfolio.edit_corporate_action', action_id=transaction.corporate_action_id))


@portfolio_bp.route('/transaction/<int:transaction_id>/edit', methods=['GET', 'POST'])
@login_required
def edit_transaction(transaction_id):
    """Edit an existing transaction"""
    transaction = Transaction.query.filter_by(
        id=transaction_id,
        user_id=current_user.id
    ).first_or_404()

    if transaction.corporate_action_id is not None:
        return _redirect_to_action(transaction)

    is_cash_transaction = transaction.type in ('DEPOSIT', 'WITHDRAWAL')

    if request.method == 'POST':
        try:
            date_str = request.form.get('date')
            notes = request.form.get('notes', '').strip()

            # Validate date (common to both paths)
            if not date_str:
                flash('Please provide a transaction date', 'error')
                return redirect(url_for('portfolio.edit_transaction', transaction_id=transaction_id))

            transaction_date = parse_date_to_date_object(date_str)
            if not transaction_date:
                flash('Invalid date format', 'error')
                return redirect(url_for('portfolio.edit_transaction', transaction_id=transaction_id))

            if is_cash_transaction:
                # === CASH TRANSACTION (DEPOSIT / WITHDRAWAL) ===
                cash_amount_str = request.form.get('cash_amount')
                currency = request.form.get('currency', transaction.currency or 'USD').strip().upper()

                if not cash_amount_str:
                    flash('Please enter the cash amount', 'error')
                    return redirect(url_for('portfolio.edit_transaction', transaction_id=transaction_id))

                try:
                    cash_amount = Decimal(cash_amount_str)
                except (InvalidOperation, ValueError):
                    flash('Invalid cash amount', 'error')
                    return redirect(url_for('portfolio.edit_transaction', transaction_id=transaction_id))

                if cash_amount <= 0:
                    flash('Cash amount must be greater than zero', 'error')
                    return redirect(url_for('portfolio.edit_transaction', transaction_id=transaction_id))

                if currency not in CurrencyService.CURRENCY_NAMES:
                    flash(UNKNOWN_CURRENCY_MESSAGE, 'error')
                    return redirect(url_for('portfolio.edit_transaction', transaction_id=transaction_id))

                # Currency conversion: the stored rate stays unless the date or currency changed
                try:
                    exchange_rate = _edit_rate(transaction, currency, transaction_date)
                except ExchangeRateUnavailable as e:
                    flash(str(e), 'error')
                    return redirect(url_for('portfolio.edit_transaction', transaction_id=transaction_id))
                cash_amount_base = cash_amount * exchange_rate

                # Update transaction
                transaction.date = transaction_date
                transaction.cash_amount = cash_amount
                transaction.cash_amount_base = cash_amount_base
                transaction.currency = currency
                transaction.exchange_rate = exchange_rate
                transaction.exchange_rate_date = transaction_date
                transaction.notes = notes

            else:
                # === STOCK TRANSACTION (BUY / SELL / DIVIDEND / etc.) ===
                quantity = request.form.get('quantity', type=int)
                price_per_share = request.form.get('price_per_share')
                fees = request.form.get('fees', '0')

                if not all([quantity, price_per_share]):
                    flash('Please fill in all required fields', 'error')
                    return redirect(url_for('portfolio.edit_transaction', transaction_id=transaction_id))

                try:
                    price_per_share = Decimal(price_per_share)
                    fees = Decimal(fees) if fees else Decimal('0.00')
                except (InvalidOperation, ValueError):
                    flash('Invalid price or fees amount', 'error')
                    return redirect(url_for('portfolio.edit_transaction', transaction_id=transaction_id))

                # A merger or spin-off fixed the shares and cost it used; only a notes edit
                # may touch a transaction it depends on (checked at the old and the new date).
                changed = (transaction.date, transaction.quantity, Decimal(str(transaction.price_per_share or 0)),
                           Decimal(str(transaction.fees or 0))) != (transaction_date, quantity, price_per_share, fees)
                if changed:
                    for on in (transaction.date, transaction_date):
                        guard_error = corporate_action_guard_error(
                            current_user.id, transaction.company_id, transaction.type, on)
                        if guard_error:
                            flash(guard_error, 'error')
                            return redirect(url_for('portfolio.edit_transaction', transaction_id=transaction_id))

                # Recalculate base currency values: the stored rate stays unless the date changed
                tx_currency = (transaction.currency
                               or transaction.company.reporting_currency
                               or CurrencyService.detect_currency_from_ticker(transaction.company.ticker_symbol))
                try:
                    exchange_rate = _edit_rate(transaction, tx_currency, transaction_date)
                except ExchangeRateUnavailable as e:
                    flash(str(e), 'error')
                    return redirect(url_for('portfolio.edit_transaction', transaction_id=transaction_id))

                # Update transaction
                transaction.date = transaction_date
                transaction.quantity = quantity
                transaction.price_per_share = price_per_share
                transaction.price_per_share_base = price_per_share * exchange_rate
                transaction.fees = fees
                transaction.fees_base = fees * exchange_rate
                transaction.exchange_rate = exchange_rate
                transaction.exchange_rate_date = transaction_date
                transaction.notes = notes

                # Recalculate portfolio position
                update_portfolio_position(transaction)
                safe_sync_outcomes(current_user.id, transaction.company_id)

            db.session.commit()

            # Recalculate cash balance
            CashService.recalculate_cash_balance(current_user.id)

            flash('Transaction updated successfully', 'success')
            return redirect(url_for('portfolio.transactions'))

        except Exception:
            current_app.logger.exception('Error updating transaction')
            db.session.rollback()
            flash('Error updating transaction. Please try again.', 'error')
            return redirect(url_for('portfolio.edit_transaction', transaction_id=transaction_id))

    # GET request — resolve currency symbol for the form
    if is_cash_transaction:
        tx_currency = transaction.currency or current_user.base_currency
    else:
        tx_currency = (transaction.currency
                       or transaction.company.reporting_currency
                       or CurrencyService.detect_currency_from_ticker(transaction.company.ticker_symbol))

    currency_symbol = CurrencyService.get_currency_symbol(tx_currency)
    return render_template('edit_transaction.html',
                           transaction=transaction,
                           currency_symbol=currency_symbol,
                           is_cash_transaction=is_cash_transaction,
                           corporate_leg_labels=CORPORATE_LEG_LABELS)


@portfolio_bp.route('/transaction/<int:transaction_id>/delete', methods=['POST'])
@login_required
def delete_transaction(transaction_id):
    """Delete a transaction"""
    transaction = Transaction.query.filter_by(
        id=transaction_id,
        user_id=current_user.id
    ).first_or_404()

    if transaction.corporate_action_id is not None:
        return _redirect_to_action(transaction)

    if transaction.type in ('BUY', 'SELL'):
        guard_error = corporate_action_guard_error(
            current_user.id, transaction.company_id, transaction.type, transaction.date)
        if guard_error:
            flash(guard_error, 'error')
            return redirect(url_for('portfolio.transactions'))

    try:
        company_id = transaction.company_id
        company_ticker = transaction.company.ticker_symbol if transaction.company else '---'
        txn_type = transaction.type

        # Delete transaction
        db.session.delete(transaction)
        db.session.commit()

        # Recalculate position for this company (skip for DEPOSIT/WITHDRAWAL)
        if txn_type not in ('DEPOSIT', 'WITHDRAWAL') and company_id:
            temp_transaction = Transaction(
                user_id=current_user.id,
                company_id=company_id,
                type='BUY',  # Doesn't matter, just for recalculation
                date=now_utc().date(),
                quantity=0,
                price_per_share=0
            )
            update_portfolio_position(temp_transaction)
            safe_sync_outcomes(current_user.id, company_id)
            db.session.commit()

        # Recalculate cash balance
        CashService.recalculate_cash_balance(current_user.id)

        flash(f'Transaction for {company_ticker} deleted successfully', 'success')

    except Exception:
        current_app.logger.exception('Error deleting transaction')
        db.session.rollback()
        flash('Error deleting transaction. Please try again.', 'error')

    return redirect(url_for('portfolio.transactions'))

