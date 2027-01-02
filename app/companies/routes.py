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

from typing import Optional
import logging
import json


from datetime import datetime
from sqlalchemy import func
from sqlalchemy.orm import joinedload
from app.utils.time_utils import now_utc
from app.services.decision_journals import exit_plan_view, opening_buy_decision
from app.services.conviction_service import current_theses
from app.services.portfolio_intelligence import compare_to_expected_cagr
from app.services.position_returns import position_return
from app.utils.auth_utils import owned_or_404
from flask import render_template, request, redirect, url_for, flash, current_app, jsonify, Response, Response
from flask_login import current_user, login_required
from app import db, cache
from app.models import (
    ResearchProject,
    Company,
    CompanyResource,
    DestinationCheckpoint,
    ChecklistAnalysis,
    QualitativeAnalysis,
    FinancialData,
    Sector,
    ResearchLog,
    ThesisEvolution,
    DecisionJournal,
    JournalEntry,
    LearningNote,
    MistakeLog,
    InvestmentPostMortem,
    Transaction,
    CorporateAction,
)
from app.models.research import FreeResearchQuestion
from app.models.portfolio import CORPORATE_LEG_LABELS, CORPORATE_LEG_TYPES
from app.services.corporate_action_display import (
    corporate_action_banners, has_corporate_leg, row_fields as corporate_row_fields,
)
from app.services.duplicate_detection import DuplicateDetectionService
from app.services.sector_service import SectorService
from app.services.export_service import export_company_journey, safe_name
from app.services.exit_watch import episodes as exit_episodes, view as exit_view
from app.services.intents import core as intents_core
from app.features import user_has_feature
from app.services.intents import buy as buy_intents
from app.services.intents import sell as sell_intents
from app.services.findings import FINDING_TYPES, GREEN_FLAG, MUST_EXIT, RED_FLAG, finding_entries
from app.companies import companies_bp
from app.celery_tasks import fetch_financial_data_task, fetch_sec_filings_task
from app.utils.ticker_validator import TickerValidator
from app.utils.decorators import json_errors
from app.services.financial_data import FinancialDataService
from app.services.price_service import PriceService
from app.services.background_tasks import BackgroundTaskService
from app.models import PortfolioPosition
from app.services.currency_service import CurrencyService
from app.services.company_state import company_state, company_states
from app.services.company_isin import check_company_isin, set_company_isin
from app.services.journal_attachments import delete_files, remove_attachments
from app.services.competitors import link_competitors, list_competitors, unlink_competitors
from app.services.research_reopen_service import ReopenNotAllowed, ResearchReopenService
from app.models.research_reopening import ResearchReopening


logger = logging.getLogger(__name__)

# Module-level singleton for financial data lookups
_financial_service = None

def get_financial_service():
    """Lazy initialization of FinancialDataService singleton."""
    global _financial_service
    if _financial_service is None:
        _financial_service = FinancialDataService()
    return _financial_service

_LADDER_TO_LIST_STATUS = {
    'held': 'Portfolio',
    'invest_decided': 'Invested',
    'watchlist': 'On Watch',
    'researching': 'Researching',
    'killed_pipeline': 'Killed',
    'killed_sweep': 'Killed',
}


def _list_status_label(state):
    """Map a ladder CompanyState to the /companies/list status vocabulary.

    'Too Hard' vs 'Passed' is a distinction the ladder itself doesn't keep
    (both are 'killed_research') -- reason text ~= too_hard_reason was set,
    which is the same signal the old per-page logic used to split them.
    States with no existing bucket here (promoted, someday, in_inbox,
    skipped, exited, untracked) fall back to the ladder's own label. The
    card/badge JS maps in list_companies.html degrade gracefully to default
    styling for a string they don't recognise, so a fallback label here
    never breaks rendering -- but LIST_STATUS_OPTIONS below MUST list every
    string this function (plus the two direct 'Portfolio'/'Watchlist'
    assignments in list_companies()) can return, because the status
    *filter* matches on exact string equality: a value with no matching
    <option> is simply unreachable by the filter, not just unstyled. Keep
    the two in sync.
    """
    if state is None:
        return 'Tracked'
    if state.key == 'killed_research':
        return 'Too Hard' if state.reason else 'Passed'
    return _LADDER_TO_LIST_STATUS.get(state.key, state.label)


# Every value list_companies()'s `status` can take, in dropdown order:
# 'Portfolio' and 'Watchlist' are assigned directly (portfolio/favorite
# membership, checked before the ladder); everything else is whatever
# _list_status_label() above can return, including its 'Tracked' fallback
# for the (practically unreachable) case where a company has no ladder
# state at all. Single source of truth for the status-filter <option> list
# in list_companies.html, which loops over this instead of hardcoding
# <option> tags -- when _list_status_label or _LADDER_TO_LIST_STATUS
# changes what it can emit, update this list too.
LIST_STATUS_OPTIONS = [
    'Portfolio', 'Invested', 'Watchlist', 'On Watch', 'Researching',
    'Promoted', 'In inbox', 'Someday', 'Passed', 'Too Hard', 'Killed',
    'Skipped at sweep', 'Exited', 'Untracked', 'Tracked',
]


# You can define this dictionary at the top of your routes.py file
EXCHANGES = {
    '': 'USA (Default)',
    '.DE': 'Germany (XETRA)',
    '.L': 'United Kingdom (LSE)',
    '.PA': 'France (Euronext Paris)',
    '.T': 'Japan (Tokyo)',
    '.TO': 'Canada (Toronto)',
    '.NS': 'India (NSE)',
    '.HK': 'Hong Kong (HKEX)',
    '.SW': 'Switzerland (SIX)'
    # Add more as needed
}

@cache.memoize(timeout=900)
def get_company_market_data(ticker):
    """
    Fetches market data for a given ticker using FinancialDataService.
    The results of this function will be cached.
    """
    logger.debug(f"Fetching market data for {ticker}")
    try:
        service = get_financial_service()
        info = service.get_ticker_info(ticker)
        if info:
            return {
                'marketCap': info.get('market_cap'),
            }
        return {'marketCap': None}
    except Exception as e:
        logger.warning(f"Market data lookup failed for {ticker}: {e}")
        return {'marketCap': None}

@companies_bp.route('/list')
@login_required
def list_companies():
    """Show all companies with client-side filtering"""
    # Load ALL companies with sectors eager-loaded (avoids N+1 on company.sector access)
    companies = Company.query.filter_by(user_id=current_user.id).options(
        joinedload(Company.sector)
    ).order_by(Company.name).all()

    # Get sets of IDs for categorization
    favorite_ids = {c.id for c in current_user.favorites.all()}
    portfolio_ids = {c.id for c in Company.query.filter_by(user_id=current_user.id, is_in_portfolio=True).all()}

    # Get sets of company IDs that have a specific analysis completed
    completed_checklist_ids = {s.company_id for s in ChecklistAnalysis.query.filter_by(user_id=current_user.id, status='completed').all()}
    swot_analysis_ids = {a.company_id for a in QualitativeAnalysis.query.filter_by(user_id=current_user.id, model_type='SWOT').all()}
    dest_analysis_ids = {c.company_id for c in DestinationCheckpoint.query.filter_by(user_id=current_user.id).all()}

    # Pre-fetch research projects (active_projects_map below needs the rows)
    all_projects = ResearchProject.query.filter_by(
        user_id=current_user.id
    ).order_by(ResearchProject.created_at.desc()).all()

    # One ladder pass for every company's display status (5 queries total,
    # not per-company) -- replaces a hand-rolled if/elif over the latest
    # research project plus a separate killed-idea lookup that missed
    # sweep kills and screening kills recorded without decision='pass'.
    states = company_states(current_user.id, [c.id for c in companies])

    # Batch compute project counts per company (single query instead of N)
    project_counts = dict(
        db.session.query(ResearchProject.company_id, func.count(ResearchProject.id))
        .filter_by(user_id=current_user.id)
        .group_by(ResearchProject.company_id)
        .all()
    )

    # Batch compute resource counts per company (single query instead of N)
    resource_counts = dict(
        db.session.query(CompanyResource.company_id, func.count(CompanyResource.id))
        .filter_by(user_id=current_user.id)
        .group_by(CompanyResource.company_id)
        .all()
    )

    # Pre-compute active projects map from already-loaded projects (no extra query)
    active_projects_map = {}
    for p in all_projects:
        if p.status == 'active' and p.company_id not in active_projects_map:
            active_projects_map[p.company_id] = p

    # Build enriched data for Jinja card view + JSON for Tabulator
    companies_data_list = []
    companies_json_list = []
    for company in companies:
        # Counts from pre-computed maps (no queries)
        project_count = project_counts.get(company.id, 0)
        doc_count = resource_counts.get(company.id, 0)
        active_project = active_projects_map.get(company.id)

        # Derive status from portfolio, favorites (bookmarks -- not part of
        # the ladder), and the company-state ladder for everything else.
        if company.id in portfolio_ids:
            status = 'Portfolio'
        elif company.id in favorite_ids:
            status = 'Watchlist'
        else:
            status = _list_status_label(states.get(company.id))

        # Compute progress from stored columns (no DB queries)
        progress = 0
        if active_project:
            cs = active_project.completed_steps or []
            ws = active_project.workflow_snapshot or []
            progress = round(len(cs) / max(len(ws), 1) * 100, 1)

        # Jinja data (for card view) — all pre-computed, no template queries needed
        companies_data_list.append({
            'company_obj': company,
            'status': status,
            'project_count': project_count,
            'doc_count': doc_count,
            'active_project': active_project,
            'progress': progress,
            'has_completed_checklist': company.id in completed_checklist_ids,
            'has_swot': company.id in swot_analysis_ids,
            'has_destination_analysis': company.id in dest_analysis_ids,
            'is_portfolio': company.id in portfolio_ids,
            'is_favorite': company.id in favorite_ids,
        })

        # JSON data (for Tabulator)
        json_entry = {
            'id': company.id,
            'name': company.name,
            'ticker': company.ticker_symbol or '',
            'sector': company.sector.display_name if company.sector else '',
            'status': status,
            'projects': project_count,
            'documents': doc_count,
            'progress': progress,
            'dashboard_url': url_for('companies.company_detail', company_id=company.id),
            'has_destination': company.id in dest_analysis_ids,
            'destination_url': url_for('companies.destination_analysis', company_id=company.id) if company.id in dest_analysis_ids else '',
            'research_url': url_for('research_workflow.project_dashboard', project_id=active_project.id) if active_project else '',
        }
        companies_json_list.append(json_entry)

    # Get all unique sectors for filter dropdown
    all_sectors = db.session.query(Sector.display_name).join(
        Company, Company.sector_id == Sector.id
    ).filter(
        Company.user_id == current_user.id
    ).distinct().order_by(Sector.display_name).all()
    sectors = [s[0] for s in all_sectors]

    return render_template('list_companies.html',
                         companies_data_list=companies_data_list,
                         companies_json=json.dumps(companies_json_list),
                         company_count=len(companies),
                         portfolio_ids=portfolio_ids,
                         favorite_ids=favorite_ids,
                         sectors=sectors,
                         status_options=LIST_STATUS_OPTIONS,
                         title="All Companies")


@companies_bp.route('/new', methods=['GET', 'POST'])
@login_required
def new_company():
    """Add a new company — ticker lookup form, then confirmation."""
    if request.method == 'POST':
        base_ticker = request.form.get('base_ticker', '').strip().upper()
        exchange_suffix = request.form.get('exchange_suffix', '')
        full_ticker = f"{base_ticker}{exchange_suffix}"

        if not base_ticker:
            flash('Please enter a ticker symbol.', 'error')
            return redirect(url_for('companies.new_company'))

        validator = TickerValidator()
        result = validator.validate_ticker(full_ticker)

        if not result.get('valid'):
            flash(f'Could not find company for ticker "{full_ticker}". {result.get("error", "")}', 'error')
            return redirect(url_for('companies.new_company'))

        return render_template('confirm_company.html',
                               name=result.get('name', full_ticker),
                               ticker=full_ticker,
                               summary=result.get('summary', ''),
                               sector=result.get('sector', ''),
                               industry=result.get('industry', ''),
                               title="Confirm Company")

    return render_template('new_company.html',
                           exchanges=EXCHANGES,
                           title="Add New Company")


@companies_bp.route('/add_confirmed', methods=['POST'])
@login_required
def add_company_confirmed():
    for key, value in request.form.items():
        print(f"  - {key}: '{value}'")

    name = request.form.get('name', '').strip() if request.form.get('name') else None
    ticker_symbol = request.form.get('ticker_symbol', '').strip() if request.form.get('ticker_symbol') else None
    summary = request.form.get('summary', '').strip() if request.form.get('summary') else None
    sector = request.form.get('sector', '').strip() if request.form.get('sector') else None
    industry = request.form.get('industry', '').strip() if request.form.get('industry') else None

    # Validate required fields
    if not name or not ticker_symbol:
        flash('Company name and ticker symbol are required.', 'error')
        return redirect(url_for('companies.new_company'))

    # Enhanced duplicate detection
    detector = DuplicateDetectionService(current_user.id)
    duplicate_check = detector.check_company_duplicates(name, ticker_symbol)

    if duplicate_check['is_duplicate']:
        # Handle duplicates with detailed messages
        for match in duplicate_check['exact_matches']:
            flash(match['message'], 'error')
        for match in duplicate_check['similar_matches']:
            if match.get('similarity', 0) > 0.9:  # Very similar names should block
                flash(match['message'], 'error')
        return redirect(url_for('companies.new_company'))

    # Show warnings for similar matches but allow creation
    for match in duplicate_check['similar_matches']:
        if match.get('similarity', 0) <= 0.9:  # Show warning but don't block
            flash(f"Warning: {match['message']}", 'warning')

    if name and ticker_symbol:
        # Find or create sector
        sector_id = None
        if sector:
            sector_obj = SectorService.find_or_create_sector(current_user.id, sector, auto_create=True)
            if sector_obj:
                sector_id = sector_obj.id

        company = Company(name=name, ticker_symbol=ticker_symbol, summary=summary, sector_id=sector_id, industry=industry, creator=current_user)
        company.reporting_currency = CurrencyService.detect_currency_from_ticker(ticker_symbol)
        db.session.add(company)
        db.session.commit()
        flash(f'Company "{name}" ({ticker_symbol}) added successfully!', 'success')
        return redirect(url_for('companies.list_companies'))
    else:
        flash('There was an error adding the company. Please try again.', 'error')
        return redirect(url_for('companies.new_company'))

@companies_bp.route('/<int:company_id>/delete', methods=['POST'])
@login_required
def delete_company(company_id):
    company_to_delete = owned_or_404(Company, company_id)

    in_action = CorporateAction.query.filter(
        CorporateAction.user_id == current_user.id,
        (CorporateAction.source_company_id == company_id) | (CorporateAction.target_company_id == company_id),
    ).first()
    if in_action is not None:
        flash(f'"{company_to_delete.name}" is part of a corporate action. Delete its corporate actions first.',
              'error')
        return redirect(url_for('companies.company_detail', company_id=company_id))

    try:
        # Two-phase deletion to handle foreign key constraints
        # Phase 1: Delete related records that reference this company

        # Delete research logs that reference this company
        ResearchLog.query.filter_by(company_id=company_id).delete()

        # Delete thesis evolution entries that reference this company
        ThesisEvolution.query.filter_by(company_id=company_id).delete()

        # Delete decision journal entries that reference this company
        DecisionJournal.query.filter_by(company_id=company_id).delete()

        # Delete journal entries that reference this company, with their attachments
        attached_files = remove_attachments(JournalEntry.company_id == company_id)
        JournalEntry.query.filter_by(company_id=company_id).delete()

        # Delete learning notes that reference this company
        LearningNote.query.filter_by(company_id=company_id).delete()

        # Delete mistake logs that reference this company
        MistakeLog.query.filter_by(company_id=company_id).delete()

        # Delete investment post-mortems that reference this company
        InvestmentPostMortem.query.filter_by(company_id=company_id).delete()

        # Commit the deletions of related records first
        db.session.commit()
        delete_files(attached_files)

        # Phase 2: Delete the company itself
        # This will now also delete its research sessions, documents, and favorite entries due to cascade settings
        db.session.delete(company_to_delete)
        db.session.commit()

        flash(f'Company "{company_to_delete.name}" and all its data have been deleted.', 'success')
    except Exception:
        current_app.logger.exception('Error deleting company')
        db.session.rollback()
        flash('Error deleting company. Please try again.', 'error')

    return redirect(url_for('companies.list_companies'))


def _gather_journey_data(company, user_id):
    """Gather all journey/timeline data for the unified company page."""
    # Determine company state
    favorite_ids = {c.id for c in current_user.favorites.all()}
    if company.is_in_portfolio:
        company_state = 'portfolio'
    elif company.id in favorite_ids:
        company_state = 'watchlist'
    else:
        company_state = 'new'

    # Get portfolio position (may be None)
    position = PortfolioPosition.query.filter_by(
        user_id=user_id,
        company_id=company.id
    ).first()

    # Get all thesis versions
    thesis_versions = ThesisEvolution.query.filter_by(
        company_id=company.id,
        user_id=user_id
    ).order_by(ThesisEvolution.created_at).all()

    # Get all destination checkpoints
    checkpoints = DestinationCheckpoint.query.filter_by(
        company_id=company.id,
        user_id=user_id
    ).order_by(DestinationCheckpoint.target_date).all()

    # Get transactions (portfolio companies, and any company a corporate action touched,
    # so a fully merged-away company keeps its history)
    show_transactions = company_state == 'portfolio' or has_corporate_leg(company.id, user_id)
    transactions = []
    if show_transactions:
        transactions = Transaction.query.filter_by(
            company_id=company.id,
            user_id=user_id
        ).order_by(Transaction.date).all()

    # Get ALL decision journals
    decision_journals = DecisionJournal.query.filter_by(
        company_id=company.id,
        user_id=user_id
    ).order_by(DecisionJournal.decision_date).all()

    # Build unified timeline
    timeline_events = []

    for thesis in thesis_versions:
        timeline_events.append({
            'type': 'thesis',
            'date': thesis.created_at.date() if thesis.created_at else now_utc().date(),
            'datetime': thesis.created_at,
            'data': thesis
        })

    for checkpoint in checkpoints:
        timeline_events.append({
            'type': 'checkpoint',
            'date': checkpoint.target_date,
            'datetime': datetime.combine(checkpoint.target_date, datetime.min.time()),
            'data': checkpoint
        })

    for txn in transactions:
        if txn.type in ['BUY', 'SELL', 'DIVIDEND', *CORPORATE_LEG_TYPES]:
            timeline_events.append({
                'type': 'transaction',
                'date': txn.date,
                'datetime': datetime.combine(txn.date, datetime.min.time()),
                'data': txn
            })

    for decision in decision_journals:
        timeline_events.append({
            'type': 'decision',
            'date': decision.decision_date,
            'datetime': datetime.combine(decision.decision_date, datetime.min.time()),
            'data': decision,
            'exit_plan': exit_plan_view(decision.exit_criteria),
        })

    # Research findings
    research_project = ResearchProject.query.filter_by(
        user_id=user_id,
        company_id=company.id
    ).first()

    # Findings are journal entries on the company, with or without a project
    flag_types = {GREEN_FLAG: 'green', RED_FLAG: 'red', MUST_EXIT: 'must_exit'}
    findings = finding_entries(user_id, company.id)
    for entry in findings:
        when = entry.created_at or now_utc()
        timeline_events.append({
            'type': 'finding',
            'date': when.date(),
            'datetime': when,
            'data': {'text': entry.content, 'flag_type': flag_types[entry.entry_type]}
        })
    findings_count = len(findings)

    # Sort timeline by datetime (most recent first)
    timeline_events.sort(key=lambda x: x['datetime'], reverse=True)

    # Journal entries count (loaded via AJAX); findings are counted separately
    journal_entries_count = JournalEntry.query.filter_by(
        user_id=user_id,
        company_id=company.id
    ).filter(JournalEntry.entry_type.notin_(FINDING_TYPES)).count()

    # Journey statistics: the current holding's return, so realized gains and dividends
    # count but a closed trade before a re-buy does not
    measured = position_return(position) if position else None
    total_return = (measured.holding_return_pct or 0) if measured else 0
    annualized_return = measured.annualized_pct if measured else None
    days_held = measured.days if measured else ((position.days_held or 0) if position else 0)

    checkpoints_met = sum(1 for cp in checkpoints if cp.status == 'Met')

    current_conviction = 0
    if thesis_versions:
        latest_thesis = max(thesis_versions, key=lambda x: x.created_at or datetime.min)
        current_conviction = latest_thesis.conviction_level or 0

    journey_stats = {
        'total_return': total_return,
        'annualized_return': annualized_return,
        'thesis_updates': len(thesis_versions),
        'checkpoints_met': checkpoints_met,
        'total_checkpoints': len(checkpoints),
        'days_held': days_held,
        'current_conviction': current_conviction,
        'notes_count': journal_entries_count
    }

    # Identify current thesis
    # Same rule as the portfolio dashboard, but with the full row for rendering
    current_thesis = current_theses(user_id, [company.id], full=True).get(company.id)

    # Research tab data: project-linked questions
    free_research_questions = []
    if research_project:
        free_research_questions = FreeResearchQuestion.query.filter_by(
            project_id=research_project.id
        ).order_by(FreeResearchQuestion.created_at).all()

    # Standalone research questions (no project, loaded for initial empty-state check)
    standalone_research_questions = FreeResearchQuestion.query.filter_by(
        company_id=company.id,
        user_id=user_id,
        project_id=None
    ).order_by(FreeResearchQuestion.order_index).all()

    # Portfolio-specific: decision journal and price staleness
    portfolio_decision_journal = None
    price_stale = False
    return_vs_expected = None
    if company_state == 'portfolio':
        portfolio_decision_journal = opening_buy_decision(user_id, company.id)
        if position:
            price_stale = PriceService.should_update_price(position)
            if (portfolio_decision_journal
                    and portfolio_decision_journal.expected_cagr is not None
                    and measured is not None):
                return_vs_expected = compare_to_expected_cagr(
                    portfolio_decision_journal.expected_cagr,
                    measured.holding_return_pct or 0,
                    measured.days,
                    measured.annualized_pct)

    return {
        'company_state': company_state,
        'position': position,
        'timeline_events': timeline_events,
        'journey_stats': journey_stats,
        'current_thesis': current_thesis,
        'is_held': bool(position and position.is_active),
        'thesis_count': len(thesis_versions),
        'checkpoint_count': len(checkpoints),
        'transaction_count': len(transactions),
        'show_transactions': show_transactions,
        'decision_count': len(decision_journals),
        'findings_count': findings_count,
        'findings': findings,
        'journal_entries_count': journal_entries_count,
        'research_project': research_project,
        'free_research_questions': free_research_questions,
        'standalone_research_questions': standalone_research_questions,
        'transactions': transactions,
        'portfolio_decision_journal': portfolio_decision_journal,
        'return_vs_expected': return_vs_expected,
        'price_stale': price_stale,
    }


def _format_intrinsic_value(company):
    """Format intrinsic value for display with appropriate unit."""
    intrinsic_display_value = ''
    intrinsic_unit = 1
    if company.intrinsic_value:
        val = company.intrinsic_value
        if val >= 1_000_000_000_000:
            intrinsic_unit = 1_000_000_000_000
            intrinsic_display_value = f"{val / intrinsic_unit:.2f}"
        elif val >= 1_000_000_000:
            intrinsic_unit = 1_000_000_000
            intrinsic_display_value = f"{val / intrinsic_unit:.2f}"
        elif val >= 1_000_000:
            intrinsic_unit = 1_000_000
            intrinsic_display_value = f"{val / intrinsic_unit:.2f}"
        else:
            intrinsic_display_value = str(val)
    return intrinsic_display_value, intrinsic_unit


def _format_intrinsic_value_label(company):
    """Format intrinsic value as a human-readable label like '$1.2T' or '$890M'."""
    if not company.intrinsic_value:
        return '—'
    val = company.intrinsic_value
    if val >= 1_000_000_000_000:
        return f"{val / 1_000_000_000_000:.1f}T"
    elif val >= 1_000_000_000:
        return f"{val / 1_000_000_000:.1f}B"
    elif val >= 1_000_000:
        return f"{val / 1_000_000:.1f}M"
    elif val >= 1_000:
        return f"{val / 1_000:.1f}K"
    else:
        return str(val)


def _buy_plan_context(company_id: int, is_held: bool, today) -> Optional[dict]:
    if not user_has_feature(current_user, 'portfolio_intelligence'):
        return None  # the plan routes are pro: no Edit or Cancel the user could not use
    view = buy_intents.views_for(current_user.id, [company_id], today).get(company_id)
    if view is None:
        return None
    intent = buy_intents.live_for(current_user.id, [company_id])[company_id]
    return {
        'view': view, 'held': is_held,
        'summary': buy_intents.company_summary(current_user.id, company_id),
        'edit': None if is_held else buy_intents.edit_context(current_user.id, intent, today),
    }


@companies_bp.route('/<int:company_id>')
@login_required
def company_detail(company_id):
    """Unified company page — merges dashboard + journey into one."""
    company = owned_or_404(Company, company_id)
    # Sell decisions, then exit-rule episodes (they read the decisions), as on Checkpoints: a sale
    # recorded since fills its decision here too. First, because a commit later in the view would
    # expire what it loaded.
    now = now_utc()
    changed = intents_core.resolve(current_user.id, now)
    if exit_episodes.resolve(current_user.id, now) or changed:
        db.session.commit()

    # Journey data (timeline, thesis, position, stats, research)
    journey_data = _gather_journey_data(company, current_user.id)

    # Ensure current price is converted to user's base currency
    position = journey_data.get('position')
    if position and not position.current_price_base:
        PriceService.update_position_price(position, force=True)

    # Competitors linked in either direction (Overview card + Research > Competitors)
    current_competitors = list_competitors(company)

    # Dashboard data: intrinsic value formatting
    intrinsic_display_value, intrinsic_unit = _format_intrinsic_value(company)
    intrinsic_value_label = _format_intrinsic_value_label(company)

    # Dashboard data: currency
    user_currency = current_user.base_currency
    currency_symbol = CurrencyService.get_currency_symbol(user_currency)

    # Resource count for Quick Actions
    resource_count = CompanyResource.query.filter_by(
        company_id=company_id, user_id=current_user.id
    ).count()

    # User's sectors for the settings dropdown
    user_sectors = SectorService.get_user_sectors_list(current_user.id)

    # Ladder state for the header badge -- single lookup, not a loop (one
    # company per page load). `company_state` (the 3-way portfolio/
    # watchlist/new local var from journey_data) drives which UI sections
    # render and is left untouched; this is the same-named ladder function,
    # aliased on import, that answers "what state is this company in" from
    # all four tables so a killed-in-research company reads as killed here
    # instead of silently reading as 'new'.
    ladder_state = company_state(current_user.id, company_id)

    # How many times this company has been round the loop already. Shown in
    # the reopen modal so a third or fourth attempt reads as the warning it is.
    reopen_count = ResearchReopening.query.filter_by(
        user_id=current_user.id, company_id=company_id).count()

    return render_template(
        'company_detail.html',
        company=company,
        exit_watch=_exit_watch_states(journey_data['findings']),
        # The live decision to sell, shown on its Must Exit rules: 'Full exit decided 18 Dec 2026 · 0% sold'
        sell_pending_summary=sell_intents.company_summary(current_user.id, company_id),
        sell_review_default=sell_intents.default_review_on(now.date()).isoformat(),
        # A live buy plan: one line when held (changed on the Checkpoints card), the plan itself when not
        buy_plan=_buy_plan_context(company_id, journey_data['is_held'], now.date()),
        # Dashboard data
        intrinsic_display_value=intrinsic_display_value,
        intrinsic_unit=intrinsic_unit,
        intrinsic_value_label=intrinsic_value_label,
        current_competitors=current_competitors,
        user_currency=user_currency,
        currency_symbol=currency_symbol,
        resource_count=resource_count,
        user_sectors=user_sectors,
        ladder_state=ladder_state,
        reopen_count=reopen_count,
        # Journey data
        company_state=journey_data['company_state'],
        position=journey_data['position'],
        timeline_events=journey_data['timeline_events'],
        journey_stats=journey_data['journey_stats'],
        corporate_banners=corporate_action_banners(company, current_user.id),
        corporate_leg_labels=CORPORATE_LEG_LABELS,
        show_transactions=journey_data['show_transactions'],
        transaction_rows=_transaction_rows(journey_data['transactions']),
        current_thesis=journey_data['current_thesis'],
        is_held=journey_data['is_held'],
        thesis_count=journey_data['thesis_count'],
        checkpoint_count=journey_data['checkpoint_count'],
        transaction_count=journey_data['transaction_count'],
        decision_count=journey_data['decision_count'],
        findings_count=journey_data['findings_count'],
        findings=journey_data['findings'],
        journal_entries_count=journey_data['journal_entries_count'],
        research_project=journey_data['research_project'],
        free_research_questions=journey_data['free_research_questions'],
        standalone_research_questions=journey_data['standalone_research_questions'],
        # Position / transactions data
        transactions=journey_data['transactions'],
        portfolio_decision_journal=journey_data['portfolio_decision_journal'],
        return_vs_expected=journey_data['return_vs_expected'],
        price_stale=journey_data['price_stale'],
        title=f"{company.name}"
    )


def _exit_watch_states(findings):
    """Check state and response of the company's live must-exit rules, {rule id: state}."""
    rule_ids = [f.id for f in findings if f.entry_type == MUST_EXIT]
    if not rule_ids:
        return {}
    return exit_view.rule_states(current_user.id, rule_ids)


def _transaction_rows(transactions):
    """The company page's transactions table rows. Leg amounts are in base currency."""
    rows = []
    for txn in transactions:
        row = {
            'id': txn.id,
            'date': txn.date.strftime('%Y-%m-%d'),
            'type': txn.type,
            'shares': txn.quantity,
            'price': float(txn.price_per_share),
            'total': txn.total_value,
            'currency_symbol': CurrencyService.get_currency_symbol(txn.currency or 'USD'),
            'notes': txn.notes or None,
        }
        row.update(corporate_row_fields(txn, current_user.base_currency))
        rows.append(row)
    return rows


@companies_bp.route('/<int:company_id>/reopen-research', methods=['POST'])
@login_required
def reopen_research(company_id):
    """Pull a rejected company back into research, from any kill stage."""
    what_changed = request.form.get('what_changed', '')

    try:
        result = ResearchReopenService.reopen(current_user.id, company_id, what_changed)
    except ReopenNotAllowed as exc:
        flash(str(exc), 'warning')
        return redirect(request.referrer or url_for('companies.company_detail',
                                                    company_id=company_id))

    if result.target == 'project':
        flash('Research reopened. Your earlier reason for passing is kept on the project.', 'success')
        return redirect(url_for('research_workflow.project_dashboard',
                                project_id=result.project_id))

    return redirect(url_for('research_workflow.intelligent_routing',
                            company_id=company_id, source='reopen'))


@companies_bp.route('/<int:company_id>/toggle_favorite', methods=['POST'])
@login_required
def toggle_favorite(company_id):
    company = owned_or_404(Company, company_id)

    if company in current_user.favorites:
        # If it's already a favorite, remove it
        current_user.favorites.remove(company)
        flash(f'"{company.name}" removed from your favorites.', 'info')
    else:
        # If it's not a favorite, add it
        current_user.favorites.append(company)
        flash(f'"{company.name}" added to your favorites!', 'success')

    db.session.commit()
    # Redirect back to the page the user was on
    return redirect(request.referrer or url_for('companies.list_companies'))

@companies_bp.route('/<int:company_id>/set_intrinsic_value', methods=['POST'])
@login_required
def set_intrinsic_value(company_id):
    company = owned_or_404(Company, company_id)

    value_str = request.form.get('value', '').replace(',', '')
    multiplier_str = request.form.get('unit_multiplier', '1')

    try:
        if value_str:
            value_float = float(value_str)
            multiplier_int = int(multiplier_str)
            # Calculate the final large number
            final_intrinsic_value = int(value_float * multiplier_int)
            company.intrinsic_value = final_intrinsic_value
        else:
            company.intrinsic_value = None # Clear the value if input is empty

        db.session.commit()
        flash("Intrinsic value updated successfully.", "success")
    except (ValueError, TypeError):
        flash("Invalid number format for intrinsic value.", "error")
    except Exception:
        current_app.logger.exception('An error occurred')
        db.session.rollback()
        flash("An error occurred. Please try again.", "error")

    return redirect(request.referrer or url_for('companies.company_detail', company_id=company.id))

@companies_bp.route('/<int:company_id>/fetch_sec_filings', methods=['POST'])
@login_required
@json_errors('Failed to start task. Please try again.')
def fetch_sec_filings(company_id):
    company = owned_or_404(Company, company_id)

    data = request.get_json(silent=True) or {}
    filing_type = data.get('filing_type', '10-K')
    years = data.get('years', 5)

    task = fetch_sec_filings_task.delay(company.id, current_user.id, years)
    BackgroundTaskService.remember_celery_task(task.id)

    return jsonify({
        'success': True,
        'task_id': task.id,
        'message': f'{years} year(s) of {filing_type} filings being fetched in the background'
    })
    
@companies_bp.route('/<int:company_id>/toggle_portfolio', methods=['POST'])
@login_required
def toggle_portfolio(company_id):
    """
    DEPRECATED: Old portfolio toggle route.
    Now redirects to transaction system for proper tracking.

    The new portfolio system requires actual transactions (BUY/SELL)
    to track shares, cost basis, and gains/losses properly.
    """
    company = owned_or_404(Company, company_id)

    # Check if already in portfolio (has active position)
    position = PortfolioPosition.query.filter_by(
        user_id=current_user.id,
        company_id=company_id,
        is_active=True
    ).first()

    if position:
        # Already in portfolio - suggest selling
        flash(f'"{company.name}" is already in your portfolio with {position.total_shares} shares. To remove, add a SELL transaction.', 'info')
        return redirect(url_for('companies.company_detail', company_id=company_id))
    else:
        # Not in portfolio - redirect to add transaction
        flash(f'To add "{company.name}" to your portfolio, please record a BUY transaction.', 'info')
        return redirect(url_for('portfolio.add_transaction') + f'?company_id={company_id}')
 

@companies_bp.route('/<int:company_id>/swot', methods=['GET', 'POST'])
@login_required
def swot_analysis(company_id):
    company = owned_or_404(Company, company_id)

    # Try to find an existing SWOT analysis for this company and user
    analysis = QualitativeAnalysis.query.filter_by(
        user_id=current_user.id,
        company_id=company.id,
        model_type='SWOT'
    ).first()

    if request.method == 'POST':
        # Get content from the four text areas
        strengths = request.form.get('strengths', '')
        weaknesses = request.form.get('weaknesses', '')
        opportunities = request.form.get('opportunities', '')
        threats = request.form.get('threats', '')

        # Store the content in a dictionary (JSON)
        content_data = {
            'strengths': strengths,
            'weaknesses': weaknesses,
            'opportunities': opportunities,
            'threats': threats
        }

        if analysis:
            # If analysis already exists, update its content
            analysis.content = content_data
        else:
            # If no analysis exists, create a new one
            analysis = QualitativeAnalysis(
                user_id=current_user.id,
                company_id=company.id,
                model_type='SWOT',
                content=content_data
            )
            db.session.add(analysis)

        try:
            db.session.commit()
            flash('SWOT analysis saved successfully.', 'success')
        except Exception:
            current_app.logger.exception('An error occurred while saving')
            db.session.rollback()
            flash('An error occurred while saving. Please try again.', 'error')

        # Preserve research workflow context if present
        project_id = request.args.get('project_id')
        step_index = request.args.get('step_index')
        if project_id and step_index:
            return redirect(url_for('companies.swot_analysis',
                                  company_id=company.id,
                                  project_id=project_id,
                                  step_index=step_index))
        else:
            return redirect(url_for('companies.swot_analysis', company_id=company.id))

    # For a GET request, prepare the existing data for the form
    existing_content = analysis.content if analysis and analysis.content else {}

    return render_template(
        'swot_analysis.html',
        title=f"SWOT Analysis for {company.name}",
        company=company,
        analysis_content=existing_content # Pass the content dictionary to the template
    )
    
@companies_bp.route('/<int:company_id>/fetch_financials', methods=['POST'])
@login_required
@json_errors('Failed to start task. Please try again.')
def fetch_financials(company_id):
    company = owned_or_404(Company, company_id)

    # Call the background task, passing only the company ID
    task = fetch_financial_data_task.delay(company.id)
    BackgroundTaskService.remember_celery_task(task.id)

    # Return JSON response with task ID for polling
    return jsonify({
        'success': True,
        'task_id': task.id,
        'message': 'Financial data fetch started in background'
    })
 
@companies_bp.route('/<int:company_id>/financials')
@login_required
def financials(company_id):
    company = owned_or_404(Company, company_id)

    # Fetch all financial data for this company, ordered by date
    all_financial_data = company.financial_data.order_by(FinancialData.period_date.asc()).all()

    # --- Prepare data for charts ---
    # We need to pivot the data from our "long" database format to a "wide" format for charting.

    chart_data = {
        'revenue': {'labels': [], 'values': []},
        'net_income': {'labels': [], 'values': []}
    }

    for data_point in all_financial_data:
        year = data_point.period_date.strftime('%Y')
        if data_point.metric_name == 'Total Revenue':
            if year not in chart_data['revenue']['labels']: # Avoid duplicate years if data is quarterly
                chart_data['revenue']['labels'].append(year)
                chart_data['revenue']['values'].append(data_point.value)
        elif data_point.metric_name == 'Net Income':
            if year not in chart_data['net_income']['labels']:
                chart_data['net_income']['labels'].append(year)
                chart_data['net_income']['values'].append(data_point.value)

    return render_template(
        'financials.html',
        title=f"Financials for {company.name}",
        company=company,
        chart_data=chart_data # Pass the prepared data to the template
    )

def _competitors_result(company, message, category, status=200):
    """Answer an add/remove competitor request.

    AJAX callers get JSON carrying the re-rendered competitor list, so the
    Research > Competitors section updates in place. A plain form post gets a
    flash and a redirect back to that same section rather than the Overview.
    """
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        competitors = list_competitors(company)
        return jsonify({
            'success': category in ('success', 'info'),
            'message': message,
            'category': category,
            'count': len(competitors),
            'html': render_template('partials/_company_competitors_list.html',
                                    company=company, current_competitors=competitors),
        }), status
    flash(message, category)
    return redirect(url_for('companies.company_detail', company_id=company.id,
                            _anchor='research/competitors'))


@companies_bp.route('/<int:company_id>/add_competitor', methods=['POST'])
@login_required
def add_competitor(company_id):
    company = owned_or_404(Company, company_id)

    competitor_id = request.form.get('competitor_id', type=int)
    if not competitor_id:
        return _competitors_result(company, 'No competitor selected.', 'error', 400)
    if competitor_id == company.id:
        return _competitors_result(company, 'A company cannot be its own competitor.', 'error', 400)

    competitor = owned_or_404(Company, competitor_id)

    # Links are stored one way but read both ways, so "already linked" checks both.
    if not link_competitors(company, competitor):
        return _competitors_result(company, f'"{competitor.name}" is already a competitor.', 'warning', 409)

    db.session.commit()
    return _competitors_result(company, f'"{competitor.name}" added as a competitor.', 'success')

@companies_bp.route('/<int:company_id>/remove_competitor/<int:competitor_id>', methods=['POST'])
@login_required
def remove_competitor(company_id, competitor_id):
    company = owned_or_404(Company, company_id)
    competitor = owned_or_404(Company, competitor_id)

    # The link may have been recorded from either company's page.
    if unlink_competitors(company.id, competitor.id):
        db.session.commit()
        return _competitors_result(company, f'"{competitor.name}" removed from competitors.', 'info')
    return _competitors_result(company, f'"{competitor.name}" is not a competitor.', 'warning', 409)

@companies_bp.route('/<int:company_id>/edit', methods=['POST'])
@login_required
def edit_company(company_id):
    """Update company details including ticker symbol, name, sector, and industry"""
    company = Company.query.get_or_404(company_id)
    is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'

    # Authorization check
    if company.user_id != current_user.id:
        if is_ajax:
            return jsonify({'success': False, 'error': 'Not authorized'}), 403
        flash("You are not authorized to edit this company.", "error")
        return redirect(url_for('companies.list_companies'))

    # Get form data
    name = request.form.get('name', '').strip()
    ticker_symbol = request.form.get('ticker_symbol', '').strip().upper()
    summary = request.form.get('summary', '').strip()
    sector_name = request.form.get('sector', '').strip()
    industry = request.form.get('industry', '').strip()

    # ISIN is optional and stays optional -- most companies will never have one
    # recorded. What is not optional is that a stored value is well formed: a
    # mistyped ISIN is a valid-looking identifier for the wrong company.
    #
    # The field is only touched when the form actually submits it. An
    # explicitly-submitted empty string still clears the value (isin_provided
    # is True, isin normalizes to None) -- but a form that omits the field
    # entirely must leave whatever is already stored alone, not wipe it.
    isin_provided = 'isin' in request.form
    isin = None
    if isin_provided:
        isin, message = check_company_isin(current_user.id, company.id, request.form.get('isin'))
        if message:
            if is_ajax:
                return jsonify({'success': False, 'error': message}), 400
            flash(message, 'error')
            return redirect(url_for('companies.company_detail', company_id=company_id))

    # Validate required fields
    if not name or not ticker_symbol:
        if is_ajax:
            return jsonify({'success': False, 'error': 'Company name and ticker symbol are required.'}), 400
        flash('Company name and ticker symbol are required.', 'error')
        return redirect(url_for('companies.company_detail', company_id=company_id))

    # Check if ticker is changing and validate it
    ticker_changed = (ticker_symbol != company.ticker_symbol)
    new_currency = None
    if ticker_changed:
        # Validate ticker with Yahoo Finance
        validator = TickerValidator()
        validation_result = validator.validate_ticker(ticker_symbol)

        if not validation_result['valid']:
            msg = f'Invalid ticker symbol: {validation_result.get("error", "Could not validate ticker")}'
            if is_ajax:
                return jsonify({'success': False, 'error': msg}), 400
            flash(msg, 'error')
            return redirect(url_for('companies.company_detail', company_id=company_id))

        # Detect the new ticker's currency
        new_currency = validation_result.get('currency')
        if not new_currency:
            new_currency = CurrencyService.detect_currency_from_ticker(ticker_symbol)

        # Check for duplicate ticker in user's companies
        existing_company = Company.query.filter_by(
            user_id=current_user.id,
            ticker_symbol=ticker_symbol
        ).filter(Company.id != company_id).first()

        if existing_company:
            msg = f'You already have a company with ticker "{ticker_symbol}": {existing_company.name}'
            if is_ajax:
                return jsonify({'success': False, 'error': msg}), 400
            flash(msg, 'error')
            return redirect(url_for('companies.company_detail', company_id=company_id))

    # Update company fields
    old_name = company.name
    old_ticker = company.ticker_symbol

    company.name = name
    company.ticker_symbol = ticker_symbol
    company.summary = summary if summary else None
    company.industry = industry if industry else None
    if isin_provided:
        set_company_isin(current_user.id, company, isin)

    # Update reporting currency when ticker changes
    if ticker_changed and new_currency:
        company.reporting_currency = new_currency

    # Handle sector
    if sector_name and sector_name != '__new__':
        sector_obj = SectorService.find_or_create_sector(current_user.id, sector_name, auto_create=True)
        if sector_obj:
            company.sector_id = sector_obj.id
    else:
        company.sector_id = None

    try:
        db.session.commit()

        # Build success message with changes summary
        changes = []
        if old_name != name:
            changes.append(f'name updated to "{name}"')
        if old_ticker != ticker_symbol:
            changes.append(f'ticker updated to "{ticker_symbol}"')
            # If ticker changed and company is in portfolio, force price update
            if company.is_in_portfolio:
                positions = PortfolioPosition.query.filter_by(
                    user_id=current_user.id,
                    company_id=company_id,
                    is_active=True
                ).all()

                for position in positions:
                    PriceService.update_position_price(position, force=True)

                if not is_ajax:
                    flash('Portfolio positions updated with new ticker symbol.', 'info')

        if is_ajax:
            msg = f'Company updated: {", ".join(changes)}' if changes else 'Company details saved.'
            return jsonify({
                'success': True,
                'message': msg,
                'name': company.name,
                'ticker_symbol': company.ticker_symbol,
                'isin': company.isin,
                'sector_name': (company.sector.display_name or company.sector.name) if company.sector else None
            })

        if changes:
            flash(f'Company updated successfully: {", ".join(changes)}', 'success')
        else:
            flash('Company details saved.', 'success')

    except Exception:
        current_app.logger.exception('Error updating company')
        db.session.rollback()
        if is_ajax:
            return jsonify({'success': False, 'error': 'Error updating company. Please try again.'}), 500
        flash('Error updating company. Please try again.', 'error')

    return redirect(url_for('companies.company_detail', company_id=company_id))

@companies_bp.route('/validate_ticker', methods=['POST'])
@login_required
def validate_ticker_api():
    """API endpoint for real-time ticker validation"""
    data = request.get_json(silent=True) or {}
    ticker = data.get('ticker', '').strip().upper()

    if not ticker:
        return jsonify({
            'valid': False,
            'error': 'Ticker symbol is required'
        }), 400

    validator = TickerValidator()
    result = validator.validate_ticker(ticker)

    return jsonify(result)


@companies_bp.route('/<int:company_id>/journey/export', methods=['POST'])
@login_required
def export_company_journey_route(company_id):
    """Export selected company journey components as a ZIP archive."""
    company = Company.query.filter_by(
        id=company_id, user_id=current_user.id
    ).first_or_404()

    # Determine company state (same logic as company_journey route)
    favorite_ids = {c.id for c in current_user.favorites.all()}
    if company.is_in_portfolio:
        company_state = 'portfolio'
    elif company.id in favorite_ids:
        company_state = 'watchlist'
    else:
        company_state = 'new'

    # Get selected components from form checkboxes
    all_components = ['thesis', 'checkpoints', 'transactions', 'decisions',
                      'journal', 'notes', 'research']
    selected = [c for c in all_components if request.form.get(f'export_{c}')]

    if not selected:
        flash('Please select at least one component to export.', 'warning')
        return redirect(url_for('companies.company_detail', company_id=company_id))

    # Guard: transactions only for portfolio companies and ones a corporate action touched
    if ('transactions' in selected and company_state != 'portfolio'
            and not has_corporate_leg(company.id, current_user.id)):
        selected.remove('transactions')

    zip_bytes = export_company_journey(
        company=company,
        user_id=current_user.id,
        components=selected,
        company_state=company_state
    )

    company_name = safe_name(company.name)
    date_str = now_utc().strftime('%Y-%m-%d')
    zip_filename = f"{company_name}_Journey_{date_str}.zip"

    return Response(
        zip_bytes,
        mimetype='application/zip',
        headers={'Content-Disposition': f'attachment; filename="{zip_filename}"'}
    )
