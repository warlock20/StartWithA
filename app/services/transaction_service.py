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

"""
Transaction Service
Handles all business logic for creating, updating, and managing portfolio transactions.
"""

import logging
from decimal import Decimal, InvalidOperation
from typing import Dict, List, Optional
from dataclasses import dataclass

from app import db
from app.models import (
    Transaction, PortfolioPosition, Company, DecisionJournal,
    ResearchProject, update_portfolio_position, ThesisEvolution
)
from app.models.portfolio import first_oversell, shares_held_on
from app.services.currency_service import CurrencyService, ExchangeRateUnavailable
from app.services.cash_service import CashService
from app.services.decision_journals import (
    inherited_thesis, opening_decision_for_buy, record_rebuy_thesis, snapshot_exit_plan,
)
from app.services.expected_return import ExpectedReturn, ExpectedReturnError, expected_return_from_form
from app.services.outcome_tracking import safe_sync_outcomes
from app.services.intents import sell as sell_intents
from app.services.findings import MUST_EXIT, add_finding, has_exit_plan
from app.services.intelligence_engine import IntelligenceEngine
from app.models.journal import NON_RESEARCH_SOURCES
from app.utils.blocknote_utils import blocknote_to_text
from app.utils.time_utils import now_utc, parse_date_to_date_object

logger = logging.getLogger(__name__)

NO_RESEARCH_THESIS_MIN_WORDS = 20
NO_RESEARCH_THESIS_MESSAGE = ('Buying {ticker} without research needs an investment thesis of at least '
                              f'{NO_RESEARCH_THESIS_MIN_WORDS} words.')
NO_RESEARCH_SOURCE_MESSAGE = 'Buying {ticker} without research needs to say where the idea came from.'
NO_EXIT_PLAN_MESSAGE = 'Add at least one must-exit rule for {ticker} before buying. Every buy needs an exit plan.'
UNKNOWN_CURRENCY_MESSAGE = 'Choose a currency from the list.'


def traded_currency(user_id: int, company_id: int) -> Optional[str]:
    """The currency of the user's latest BUY or SELL of the company, or None if never traded."""
    last = (Transaction.query
            .filter(Transaction.user_id == user_id, Transaction.company_id == company_id,
                    Transaction.type.in_(('BUY', 'SELL')), Transaction.currency.isnot(None))
            .order_by(Transaction.date.desc(), Transaction.id.desc()).first())
    return last.currency if last else None


def oversell_error(transaction: Transaction, ticker: str, held_on_date: int) -> str:
    """What to tell the user when a SELL takes the holding below zero, then or at a later sale."""
    bad = first_oversell(transaction.company_id, transaction.user_id)
    if bad is None:
        return ''
    day = f'{transaction.date.day} {transaction.date.strftime("%b %Y")}'
    if bad.id == transaction.id:
        return f'You held {held_on_date:,} shares of {ticker} on {day}, so you cannot sell {transaction.quantity:,}.'
    later = f'{bad.date.day} {bad.date.strftime("%b %Y")}'
    return (f'Selling {transaction.quantity:,} shares of {ticker} on {day} would leave too few shares '
            f'for your sale of {bad.quantity:,} on {later}.')


def corporate_action_guard_error(user_id: int, company_id: int, transaction_type: str,
                                 transaction_date) -> Optional[str]:
    """
    Why a transaction of this type on this date may not be added, changed or deleted
    because of a corporate action on the company, or None when it may.

    A merger fixes the shares it converts and a spin-off fixes the cost it moves, so a
    BUY or SELL dated before either would unbalance it; after a merger the company has
    no shares left to trade. Shared by add, edit, delete and the importer.
    """
    if transaction_type not in ('BUY', 'SELL', 'DIVIDEND'):
        return None
    company = db.session.get(Company, company_id)
    ticker = company.ticker_symbol if company else ''

    # A merged-away company has no shares left to trade
    merger_out = Transaction.query.filter(
        Transaction.user_id == user_id,
        Transaction.company_id == company_id,
        Transaction.type == 'MERGER_OUT',
        Transaction.date <= transaction_date,
    ).order_by(Transaction.date.asc(), Transaction.id.asc()).first()
    if merger_out:
        target = merger_out.corporate_action.target_company if merger_out.corporate_action else None
        if target:
            return (f'{ticker} merged into {target.ticker_symbol} on '
                    f'{merger_out.date.isoformat()}; log transactions on the new holding.')
        return f'{ticker} was acquired for cash on {merger_out.date.isoformat()}; it can no longer be traded.'

    if transaction_type == 'DIVIDEND':
        return None

    # A BUY or SELL dated before the merger would change the shares the merger converted
    later_merger = Transaction.query.filter(
        Transaction.user_id == user_id,
        Transaction.company_id == company_id,
        Transaction.type == 'MERGER_OUT',
        Transaction.date > transaction_date,
    ).order_by(Transaction.date.asc(), Transaction.id.asc()).first()
    if later_merger:
        return (f'{ticker} was merged on {later_merger.date.isoformat()}. '
                f'Delete the merger, add this transaction, then record the merger again.')

    # ...and one dated before a spin-off would change the cost base the spin-off split
    later_spinoff = Transaction.query.filter(
        Transaction.user_id == user_id,
        Transaction.company_id == company_id,
        Transaction.type == 'SPINOFF_PARENT',
        Transaction.date > transaction_date,
    ).order_by(Transaction.date.asc(), Transaction.id.asc()).first()
    if later_spinoff:
        return (f'{ticker} had a spin-off on {later_spinoff.date.isoformat()}. '
                f'Delete the spin-off, change this transaction, then record the spin-off again.')
    return None


def thesis_word_count(thesis):
    """Words in a posted thesis. It arrives as BlockNote JSON, so count the text, not the raw string."""
    return len(blocknote_to_text(thesis or '').split())


@dataclass
class TransactionValidationResult:
    """Result of transaction validation"""
    is_valid: bool
    error_message: Optional[str] = None
    warnings: List = None

    def __post_init__(self):
        if self.warnings is None:
            self.warnings = []


@dataclass
class TransactionCreationResult:
    """Result of transaction creation"""
    success: bool
    transaction: Optional[Transaction] = None
    redirect_url: Optional[str] = None
    redirect_kwargs: dict = None
    message: Optional[str] = None
    error: Optional[str] = None
    warnings: List = None
    decision_journal_required: bool = False

    def __post_init__(self):
        if self.warnings is None:
            self.warnings = []
        if self.redirect_kwargs is None:
            self.redirect_kwargs = {}


class TransactionService:
    """Service for handling portfolio transaction operations"""

    @staticmethod
    def validate_cash_transaction_data(
        transaction_type: str,
        date_str: str,
        cash_amount: str,
        fees: str = '0'
    ) -> TransactionValidationResult:
        """
        Validate DEPOSIT/WITHDRAWAL transaction data.
        """
        if not all([transaction_type, date_str, cash_amount]):
            return TransactionValidationResult(
                is_valid=False,
                error_message='Please fill in all required fields'
            )

        transaction_date = parse_date_to_date_object(date_str)
        if not transaction_date:
            return TransactionValidationResult(
                is_valid=False,
                error_message='Invalid date format'
            )

        if transaction_date > now_utc().date():
            return TransactionValidationResult(
                is_valid=False,
                error_message='Transaction date cannot be in the future'
            )

        try:
            amount_decimal = Decimal(cash_amount)
        except (InvalidOperation, ValueError):
            return TransactionValidationResult(
                is_valid=False,
                error_message='Invalid amount'
            )

        if amount_decimal <= 0:
            return TransactionValidationResult(
                is_valid=False,
                error_message='Amount must be greater than zero'
            )

        return TransactionValidationResult(is_valid=True)

    @staticmethod
    def validate_transaction_data(
        user_id: int,
        company_id: int,
        transaction_type: str,
        date_str: str,
        quantity: int,
        price_per_share: str,
        fees: str = '0'
    ) -> TransactionValidationResult:
        """
        Validate transaction input data.

        Returns:
            TransactionValidationResult with is_valid flag and error_message if invalid
        """
        # Check required fields
        if not all([company_id, transaction_type, date_str, quantity, price_per_share]):
            return TransactionValidationResult(
                is_valid=False,
                error_message='Please fill in all required fields'
            )

        # Validate company belongs to user
        company = Company.query.filter_by(id=company_id, user_id=user_id).first()
        if not company:
            return TransactionValidationResult(
                is_valid=False,
                error_message='Invalid company selected'
            )

        # Parse and validate date
        transaction_date = parse_date_to_date_object(date_str)
        if not transaction_date:
            return TransactionValidationResult(
                is_valid=False,
                error_message='Invalid date format'
            )

        # Validate date not in future
        if transaction_date > now_utc().date():
            return TransactionValidationResult(
                is_valid=False,
                error_message='Transaction date cannot be in the future'
            )

        guard_error = corporate_action_guard_error(user_id, company_id, transaction_type, transaction_date)
        if guard_error:
            return TransactionValidationResult(is_valid=False, error_message=guard_error)

        # Every buy, opening or top-up, needs an active must-exit rule on the company
        if transaction_type == 'BUY' and not has_exit_plan(user_id, company_id):
            return TransactionValidationResult(
                is_valid=False,
                error_message=NO_EXIT_PLAN_MESSAGE.format(ticker=company.ticker_symbol)
            )

        # Parse numeric values
        try:
            price_decimal = Decimal(price_per_share)
            fees_decimal = Decimal(fees) if fees else Decimal('0.00')
        except (InvalidOperation, ValueError):
            return TransactionValidationResult(
                is_valid=False,
                error_message='Invalid price or fees amount'
            )

        # Validate quantity
        if quantity <= 0:
            return TransactionValidationResult(
                is_valid=False,
                error_message='Quantity must be greater than zero'
            )

        # Validate price
        if price_decimal <= 0:
            return TransactionValidationResult(
                is_valid=False,
                error_message='Price per share must be greater than zero'
            )

        # Additional validation for SELL transactions
        if transaction_type == 'SELL':
            position = PortfolioPosition.query.filter_by(
                user_id=user_id,
                company_id=company_id
            ).first()

            if not position or position.total_shares < quantity:
                owned_shares = position.total_shares if position else 0
                return TransactionValidationResult(
                    is_valid=False,
                    error_message=f'Cannot sell {quantity} shares. You only own {owned_shares} shares of {company.ticker_symbol}'
                )

        # A dividend can only come from a company the user has held. The form
        # hides the others, but that is client-side only.
        if transaction_type == 'DIVIDEND':
            position = PortfolioPosition.query.filter_by(
                user_id=user_id,
                company_id=company_id
            ).first()

            if not position:
                return TransactionValidationResult(
                    is_valid=False,
                    error_message=f'Cannot record a dividend for {company.ticker_symbol}. You have never held shares in it'
                )

        return TransactionValidationResult(is_valid=True)

    @staticmethod
    def check_intelligence_warnings(
        user_id: int,
        company_id: int,
        transaction_type: str,
        quantity: int,
        price_per_share: Decimal
    ) -> List:
        """
        Check for intelligence engine warnings before transaction.

        Returns:
            List of Warning objects
        """
        warnings = []

        if transaction_type == 'BUY':
            try:
                amount = float(quantity) * float(price_per_share)
                engine = IntelligenceEngine(user_id)
                warnings = engine.check_buy_transaction(company_id, amount)
            except Exception as e:
                logger.warning(f"Failed to check intelligence warnings: {e}")

        return warnings

    @staticmethod
    def create_transaction(
        user_id: int,
        form_data: Dict,
        user_base_currency: str = 'USD'
    ) -> TransactionCreationResult:
        """
        Create a new transaction with full business logic.

        Args:
            user_id: User ID
            form_data: Form data dictionary from request.form
            user_base_currency: User's base currency

        Returns:
            TransactionCreationResult with success status and details
        """
        try:
            transaction_type = form_data.get('type')

            # === DEPOSIT / WITHDRAWAL ===
            if transaction_type in ('DEPOSIT', 'WITHDRAWAL'):
                return TransactionService._create_cash_transaction(
                    user_id=user_id,
                    form_data=form_data,
                    transaction_type=transaction_type,
                    user_base_currency=user_base_currency
                )

            # === BUY / SELL / DIVIDEND ===
            # Extract form data
            company_id = int(form_data.get('company_id'))
            date_str = form_data.get('date')
            quantity = int(form_data.get('quantity'))
            price_per_share = form_data.get('price_per_share')
            fees = form_data.get('fees', '0')
            notes = form_data.get('notes', '').strip()
            currency = form_data.get('currency', 'USD').strip().upper()
            if currency not in CurrencyService.CURRENCY_NAMES:
                return TransactionCreationResult(success=False, error=UNKNOWN_CURRENCY_MESSAGE)

            # Rules typed on the buy form count towards the exit plan, so they are added
            # before validation (the check sees them through autoflush) and thrown away
            # again if the buy is refused.
            if transaction_type == 'BUY' and hasattr(form_data, 'getlist'):
                if Company.query.filter_by(id=company_id, user_id=user_id).first():
                    signals = form_data.getlist('new_exit_rule_signal')
                    texts = form_data.getlist('new_exit_rule_text')
                    for index, text in enumerate(texts):
                        if text.strip():
                            add_finding(user_id, company_id, MUST_EXIT, text,
                                        signal=signals[index] if index < len(signals) else None)

            # Validate
            validation = TransactionService.validate_transaction_data(
                user_id=user_id,
                company_id=company_id,
                transaction_type=transaction_type,
                date_str=date_str,
                quantity=quantity,
                price_per_share=price_per_share,
                fees=fees
            )

            if not validation.is_valid:
                db.session.rollback()
                return TransactionCreationResult(
                    success=False,
                    error=validation.error_message
                )

            if transaction_type == 'BUY':
                try:
                    expected_return_from_form(form_data)
                except ExpectedReturnError as e:
                    db.session.rollback()
                    return TransactionCreationResult(success=False, error=str(e))

            # Get company
            company = Company.query.filter_by(id=company_id, user_id=user_id).first()

            # Handle BUY-specific logic. This gate runs before anything that can commit
            # (the FX lookup caches its rate), so a refusal still rolls back the inline rules.
            bought_without_research = False
            is_add_to_position = False
            add_position_reason = None
            add_position_notes = None
            thesis_updated = False

            if transaction_type == 'BUY':
                # Check for existing position
                existing_position = PortfolioPosition.query.filter_by(
                    user_id=user_id,
                    company_id=company_id
                ).first()

                if existing_position and existing_position.total_shares > 0:
                    is_add_to_position = True
                    add_position_reason = form_data.get('add_position_reason')
                    add_position_notes = form_data.get('add_position_notes', '').strip()
                    thesis_updated = form_data.get('thesis_updated') == 'true'
                else:
                    # Check for research
                    research_project = ResearchProject.query.filter_by(
                        company_id=company_id,
                        user_id=user_id
                    ).first()

                    if not research_project:
                        bought_without_research = True
                        # An unresearched opening buy must say why: a thesis and where the idea came from
                        error = None
                        if thesis_word_count(form_data.get('investment_thesis', '')) < NO_RESEARCH_THESIS_MIN_WORDS:
                            error = NO_RESEARCH_THESIS_MESSAGE
                        elif form_data.get('non_research_source', '').strip() not in NON_RESEARCH_SOURCES:
                            error = NO_RESEARCH_SOURCE_MESSAGE
                        if error:
                            # Also throws away the inline exit rules added above
                            db.session.rollback()
                            return TransactionCreationResult(
                                success=False,
                                error=error.format(ticker=company.ticker_symbol),
                                decision_journal_required=True
                            )

            # Parse values
            transaction_date = parse_date_to_date_object(date_str)
            price_per_share_decimal = Decimal(price_per_share)
            fees_decimal = Decimal(fees) if fees else Decimal('0.00')

            # Currency conversion. No rate means no base values, so the trade is refused rather
            # than saved at a made-up rate of 1.
            try:
                exchange_rate = CurrencyService.get_exchange_rate(
                    from_currency=currency,
                    to_currency=user_base_currency,
                    rate_date=transaction_date,
                    strict=True
                )
            except ExchangeRateUnavailable as e:
                db.session.rollback()
                return TransactionCreationResult(success=False, error=str(e))

            price_per_share_base = price_per_share_decimal * exchange_rate
            fees_base = fees_decimal * exchange_rate

            # Check for intelligence warnings (the portfolio is valued in the base currency)
            warnings = TransactionService.check_intelligence_warnings(
                user_id=user_id,
                company_id=company_id,
                transaction_type=transaction_type,
                quantity=quantity,
                price_per_share=price_per_share_base
            )
            # A sale in another currency than the earlier trades: allowed (dual listings), but said
            if transaction_type == 'SELL':
                earlier = traded_currency(user_id, company_id)
                if earlier and earlier != currency:
                    warnings.append(f'You traded {company.ticker_symbol} in {earlier} before; '
                                    f'this sale is recorded in {currency}. Check that is the currency you sold in.')
            # Buying while a sell decision is pending: a warning, not a block
            if transaction_type == 'BUY':
                intent = sell_intents.live_for(user_id, [company_id]).get(company_id)
                if intent is not None:
                    warnings.append(sell_intents.buy_warning(intent, company.ticker_symbol))

            # Log currency conversion
            if currency != user_base_currency:
                logger.debug(f"Currency conversion: {currency} → {user_base_currency}")
                logger.debug(f"Exchange rate: {exchange_rate}")
                logger.debug(f"Price: {currency} {price_per_share_decimal} → {user_base_currency} {price_per_share_base}")

            # Create transaction
            transaction = Transaction(
                user_id=user_id,
                company_id=company_id,
                type=transaction_type,
                date=transaction_date,
                quantity=quantity,
                currency=currency,
                price_per_share=price_per_share_decimal,
                fees=fees_decimal,
                price_per_share_base=price_per_share_base,
                fees_base=fees_base,
                exchange_rate=exchange_rate,
                exchange_rate_date=transaction_date,
                notes=notes,
                bought_without_research=bought_without_research,
                is_add_to_position=is_add_to_position,
                add_position_reason=add_position_reason,
                add_position_notes=add_position_notes,
                thesis_updated=thesis_updated
            )

            # A sale is checked against the shares held on its date, and against the sales after it
            # (the validation above only compared with today's holding)
            if transaction_type == 'SELL':
                oversold_before = first_oversell(company_id, user_id) is not None
                held_on_date = shares_held_on(company_id, user_id, transaction_date)

            db.session.add(transaction)
            db.session.flush()

            if transaction_type == 'SELL' and not oversold_before:
                error = oversell_error(transaction, company.ticker_symbol, held_on_date)
                if error:
                    db.session.rollback()
                    return TransactionCreationResult(success=False, error=error)

            # Update portfolio position
            update_portfolio_position(transaction)

            # Create decision journal (handled separately for complexity)
            decision_journal = TransactionService._create_decision_journal(
                user_id=user_id,
                company_id=company_id,
                transaction=transaction,
                transaction_type=transaction_type,
                transaction_date=transaction_date,
                form_data=form_data,
                bought_without_research=bought_without_research,
                is_add_to_position=is_add_to_position
            )

            if decision_journal:
                # Through the relationship: a top-up's parent lookup has already loaded it as None
                transaction.decision_journal = decision_journal

            # Rebuild research outcomes (after the journal link so the sync sees it).
            # A sync failure must never lose the transaction.
            if transaction_type in ('BUY', 'SELL'):
                safe_sync_outcomes(user_id, company_id)

            db.session.commit()

            # Update cash balance (may auto-create deposit if cash goes negative)
            cash_notice = CashService.update_after_transaction(user_id, transaction)
            if cash_notice:
                warnings.append(cash_notice)

            # Determine redirect
            redirect_url = 'portfolio.dashboard'
            redirect_kwargs = {}
            if transaction_type == 'SELL' and decision_journal:
                redirect_url = 'portfolio.sell_postmortem'
                redirect_kwargs = {'journal_id': decision_journal.id}
            elif is_add_to_position and thesis_updated:
                # "My reason has changed": record it as a new thesis version
                redirect_url = 'portfolio.add_thesis_version'
                redirect_kwargs = {'company_id': company_id}

            return TransactionCreationResult(
                success=True,
                transaction=transaction,
                redirect_url=redirect_url,
                redirect_kwargs=redirect_kwargs,
                message=f'{transaction_type} transaction for {company.ticker_symbol} recorded successfully',
                warnings=warnings
            )

        except Exception as e:
            db.session.rollback()
            logger.error(f"Error creating transaction: {e}", exc_info=True)
            return TransactionCreationResult(
                success=False,
                error=f'Error adding transaction: {str(e)}'
            )

    @staticmethod
    def _create_cash_transaction(
        user_id: int,
        form_data: Dict,
        transaction_type: str,
        user_base_currency: str = 'USD'
    ) -> TransactionCreationResult:
        """Create a DEPOSIT or WITHDRAWAL transaction."""
        date_str = form_data.get('date')
        cash_amount_str = form_data.get('cash_amount', '0')
        fees = form_data.get('fees', '0')
        notes = form_data.get('notes', '').strip()
        currency = form_data.get('currency', 'USD').strip().upper()

        # Validate
        validation = TransactionService.validate_cash_transaction_data(
            transaction_type=transaction_type,
            date_str=date_str,
            cash_amount=cash_amount_str,
            fees=fees
        )

        if not validation.is_valid:
            return TransactionCreationResult(
                success=False,
                error=validation.error_message
            )

        transaction_date = parse_date_to_date_object(date_str)
        cash_amount = Decimal(cash_amount_str)
        fees_decimal = Decimal(fees) if fees else Decimal('0.00')

        if currency not in CurrencyService.CURRENCY_NAMES:
            return TransactionCreationResult(success=False, error=UNKNOWN_CURRENCY_MESSAGE)

        # Currency conversion for cash amount
        try:
            exchange_rate = CurrencyService.get_exchange_rate(
                from_currency=currency,
                to_currency=user_base_currency,
                rate_date=transaction_date,
                strict=True
            )
        except ExchangeRateUnavailable as e:
            return TransactionCreationResult(success=False, error=str(e))

        cash_amount_base = cash_amount * exchange_rate
        fees_base = fees_decimal * exchange_rate

        transaction = Transaction(
            user_id=user_id,
            type=transaction_type,
            date=transaction_date,
            currency=currency,
            cash_amount=cash_amount,
            cash_amount_base=cash_amount_base,
            fees=fees_decimal,
            fees_base=fees_base,
            exchange_rate=exchange_rate,
            exchange_rate_date=transaction_date,
            notes=notes
        )

        db.session.add(transaction)
        db.session.commit()

        # Update cash balance
        CashService.update_after_transaction(user_id, transaction)

        label = 'Deposit' if transaction_type == 'DEPOSIT' else 'Withdrawal'
        return TransactionCreationResult(
            success=True,
            transaction=transaction,
            redirect_url='portfolio.dashboard',
            message=f'{label} of {currency} {cash_amount:,.2f} recorded successfully'
        )

    @staticmethod
    def _create_decision_journal(
        user_id: int,
        company_id: int,
        transaction: Transaction,
        transaction_type: str,
        transaction_date,
        form_data: Dict,
        bought_without_research: bool,
        is_add_to_position: bool
    ) -> Optional[DecisionJournal]:
        """
        Create the decision journal for a BUY or SELL and snapshot the exit plan onto it.

        Every BUY is its own decision. One that opens a holding period is an opening
        decision (no parent); a top-up links to the period's opening decision, or
        becomes the opening itself when the period has none (opened by a merger or
        spin-off, or a pre-#434 re-buy that got no journal).
        """
        if transaction_type == 'BUY':
            expected = expected_return_from_form(form_data)  # Checked in create_transaction
            if is_add_to_position:
                journal = TransactionService._top_up_journal(
                    user_id, company_id, transaction, transaction_date, form_data, expected)
            else:
                if bought_without_research:
                    investment_thesis = form_data.get('investment_thesis', '').strip()
                    word_count = thesis_word_count(investment_thesis)
                    thesis_depth = 'comprehensive' if word_count > 100 else ('brief' if word_count >= 50 else 'minimal')

                    journal = DecisionJournal(
                        user_id=user_id,
                        company_id=company_id,
                        decision_type='BUY',
                        decision_date=transaction_date,
                        investment_thesis=investment_thesis,
                        confidence_score=form_data.get('confidence_score', type=int),
                        expected_cagr=expected.cagr,
                        expected_timeframe=expected.timeframe_months,
                        is_portfolio_decision=True,
                        thesis_depth=thesis_depth,
                        thesis_word_count=word_count,
                        non_research_source=form_data.get('non_research_source', '').strip()
                    )

                    # A re-buy after a full sell starts a new thesis version
                    rebuy_version = record_rebuy_thesis(
                        transaction, investment_thesis, form_data.get('confidence_score', type=int), expected)

                    # Create ThesisEvolution Version 0 for non-research purchases
                    # Check if version 0 already exists for this company
                    existing_v0 = ThesisEvolution.query.filter_by(
                        user_id=user_id,
                        company_id=company_id,
                        version=0
                    ).first()

                    if rebuy_version is None and not existing_v0 and investment_thesis:
                        thesis_evolution = ThesisEvolution(
                            user_id=user_id,
                            company_id=company_id,
                            version=0,
                            thesis=investment_thesis,
                            change_summary='Initial investment thesis from direct purchase',
                            change_trigger=f'Buy transaction without research ({form_data.get("non_research_source", "unknown")})',
                            conviction_level=form_data.get('confidence_score', type=int),  # Set from transaction form
                            is_current=True,
                            created_at=transaction_date or now_utc()
                        )
                        db.session.add(thesis_evolution)
                        logger.info(f"Created ThesisEvolution v0 for company {company_id} from non-research purchase")

                else:
                    research_project = ResearchProject.query.filter_by(
                        company_id=company_id,
                        user_id=user_id
                    ).first()

                    if research_project:
                        journal = DecisionJournal(
                            user_id=user_id,
                            company_id=company_id,
                            decision_type='BUY',
                            decision_date=transaction_date,
                            investment_thesis=research_project.investment_thesis or 'Investment thesis from research',
                            confidence_score=form_data.get('confidence_score', type=int),
                            expected_cagr=expected.cagr,
                            expected_timeframe=expected.timeframe_months,
                            is_portfolio_decision=True,
                            linked_research_id=research_project.id,
                            thesis_depth='comprehensive'
                        )
                        # A re-buy after a full sell starts a new thesis version
                        record_rebuy_thesis(transaction, research_project.investment_thesis,
                                            form_data.get('confidence_score', type=int), expected)
                    else:
                        return None

        elif transaction_type == 'SELL':
            journal = DecisionJournal(
                user_id=user_id,
                company_id=company_id,
                decision_type='SELL',
                decision_date=transaction_date,
                investment_thesis=(f'Selling {transaction.quantity} shares at '
                                   f'{CurrencyService.get_currency_symbol(transaction.currency or "USD")}'
                                   f'{transaction.price_per_share:,.2f}'),
                is_portfolio_decision=True
            )

        else:
            return None

        snapshot_exit_plan(journal)
        db.session.add(journal)
        db.session.flush()
        return journal

    @staticmethod
    def _top_up_journal(user_id: int, company_id: int, transaction: Transaction,
                        transaction_date, form_data: Dict, expected: ExpectedReturn) -> DecisionJournal:
        """
        A top-up's own BUY decision. It copies the current thesis unchanged (a changed
        reason goes through the thesis-version page) and links to the opening decision
        of the holding period the (flushed) transaction lands in, which for a backdated
        buy can be an earlier one. The "why add now" note stays on the transaction.
        """
        parent = opening_decision_for_buy(transaction)
        investment_thesis = inherited_thesis(user_id, company_id, parent)

        return DecisionJournal(
            user_id=user_id,
            company_id=company_id,
            decision_type='BUY',
            decision_date=transaction_date,
            investment_thesis=investment_thesis,
            confidence_score=form_data.get('confidence_score', type=int),
            expected_cagr=expected.cagr,
            expected_timeframe=expected.timeframe_months,
            is_portfolio_decision=True,
            parent_decision_id=parent.id if parent is not None else None,
            linked_research_id=parent.linked_research_id if parent is not None else None,
        )
