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

'''
API routes for portfolio-related AJAX calls.
'''
import logging
from functools import wraps
from flask import request, jsonify, url_for
from flask_login import login_required, current_user
from app.services.intelligence_engine import IntelligenceEngine
from app.utils.response_utils import json_error, json_not_found

from app.portfolio import portfolio_bp
from app.models import Company, JournalEntry, PortfolioPosition
from app.journal_enhanced.utils import extract_tags_from_content
from app import db, limiter
from app.constants import RATELIMIT_AI

from app.services.currency_service import CurrencyService, ExchangeRateUnavailable
from app.services.price_service import PriceService
from app.services.position_returns import holding_return_fields, position_return, position_returns
from app.services.thesis_analysis import get_quick_thesis_assessment, analyze_thesis
from app.services.financial_data import FinancialDataService
from app.utils.blocknote_utils import blocknote_to_html
from app.utils.decorators import json_errors, require_ai_tokens
from app.utils.time_utils import parse_date_to_date_object
from app.services.findings import FINDING_TYPES

logger = logging.getLogger(__name__)

# max_tokens 2000 for the reply, plus the thesis and context going in
THESIS_ANALYSIS_TOKEN_ESTIMATE = 3000


def _require_ai_consent(f):
    """403 JSON unless the current user has AI features turned on."""
    @wraps(f)
    def decorated(*args, **kwargs):
        if not current_user.ai_consent_given:
            return jsonify({
                'success': False,
                'error': 'AI analysis needs AI features turned on.'
            }), 403
        return f(*args, **kwargs)
    return decorated

@portfolio_bp.route('/api/check-warnings', methods=['POST'])
@login_required
def check_transaction_warnings():
    """
    API endpoint to check warnings before transaction.
    Called via AJAX as user fills out the form.
    
    Request JSON:
        {
            "company_id": 123,
            "transaction_type": "BUY",
            "quantity": 100,
            "price_per_share": 150.00,
            "currency": "USD",       (optional, default the base currency)
            "date": "2026-12-18"     (optional, default today)
        }
    
    Response JSON:
        {
            "warnings": [...],
            "count": 3,
            "has_high_severity": true
        }
    """    
    data = request.get_json(silent=True) or {}
    
    if not data:
        return jsonify({'warnings': [], 'count': 0, 'has_high_severity': False})
    
    company_id = data.get('company_id')
    transaction_type = data.get('transaction_type')
    quantity = data.get('quantity')
    price_per_share = data.get('price_per_share')
    
    warnings = []
    
    # Only check warnings for BUY transactions
    if transaction_type == 'BUY' and company_id and quantity and price_per_share:
        try:
            # The portfolio is valued in the base currency, so the buy is too
            base_currency = current_user.base_currency or 'USD'
            currency = str(data.get('currency') or base_currency).upper()
            rate_date = parse_date_to_date_object(data.get('date')) if data.get('date') else None
            rate = CurrencyService.get_exchange_rate(currency, base_currency, rate_date, strict=True)
            amount = float(quantity) * float(price_per_share) * float(rate)
            engine = IntelligenceEngine(current_user.id)
            warnings = engine.check_buy_transaction(int(company_id), amount)
        except (ValueError, TypeError, ExchangeRateUnavailable):
            # Invalid input or no rate: return no warnings
            pass
    
    # Convert warnings to JSON-serializable format
    warnings_data = [
        {
            'code': w.code,
            'severity': w.severity,
            'category': w.category,
            'title': w.title,
            'message': w.message,
            'data': w.data,
            'action_url': w.action_url,
            'dismissible': w.dismissible
        }
        for w in warnings
    ]
    
    has_high = any(w['severity'] == 'high' for w in warnings_data)
    
    return jsonify({
        'warnings': warnings_data,
        'count': len(warnings_data),
        'has_high_severity': has_high
    })
    
@portfolio_bp.route('/api/analyze-thesis', methods=['POST'])
@login_required
@limiter.limit(RATELIMIT_AI)
@json_errors('Failed to analyze thesis')
@_require_ai_consent
@require_ai_tokens(THESIS_ANALYSIS_TOKEN_ESTIMATE)
def analyze_investment_thesis():
    """
    API endpoint to analyze investment thesis quality.
    
    Request JSON:
        {
            "thesis": "My investment thesis text...",
            "company_id": 123,  // optional
            "expected_cagr": 15.0,  // optional, expected CAGR (% a year)
            "expected_timeframe": 12,  // optional, expected holding period (months)
            "confidence_score": 8  // optional (1-10)
        }
    
    Response JSON:
        {
            "success": true,
            "analysis": {
                "quality_score": 75,
                "quality_grade": "C",
                "summary": "...",
                "strengths": [...],
                "weaknesses": [...],
                "risk_flags": [...],
                "suggested_questions": [...],
                "missing_elements": [...],
                ...
            }
        }
    """
    data = request.get_json(silent=True) or {}
        
    if not data:
        return jsonify({
            'success': False,
            'error': 'No data provided'
        }), 400
        
    thesis = data.get('thesis', '').strip()
        
    if not thesis:
        return jsonify({
            'success': False,
            'error': 'Thesis text is required'
        }), 400
        
    # Get company context if provided
    company_name = None
    ticker = None
    sector = None
        
    company_id = data.get('company_id')
    if company_id:
        company = Company.query.filter_by(
            id=company_id,
            user_id=current_user.id
        ).first()
        if company:
            company_name = company.name
            ticker = company.ticker_symbol
            sector = company.sector.display_name if company.sector else None
        
    # Analyze thesis
    result = analyze_thesis(
        thesis=thesis,
        company_name=company_name,
        ticker=ticker,
        sector=sector,
        expected_cagr=data.get('expected_cagr'),
        expected_timeframe=data.get('expected_timeframe'),
        confidence_score=data.get('confidence_score')
    )

    # Charge only when the LLM produced the result, not the rule-based fallback
    if result.ai_generated:
        current_user.increment_ai_tokens(THESIS_ANALYSIS_TOKEN_ESTIMATE)

    return jsonify({
        'success': True,
        'analysis': result.to_dict()
    })


@portfolio_bp.route('/api/thesis-quick-check', methods=['POST'])
@login_required
def quick_thesis_check():
    """
    Quick thesis assessment for real-time feedback.
    Lightweight check without full AI analysis.
    
    Request JSON:
        {"thesis": "My thesis text..."}
    
    Response JSON:
        {
            "word_count": 45,
            "has_minimum_length": true,
            "elements_detected": 2,
            "has_valuation": true,
            "has_risks": false,
            ...
        }
    """
    
    try:
        data = request.get_json(silent=True) or {}
        thesis = data.get('thesis', '') if data else ''
        
        result = get_quick_thesis_assessment(thesis)
        
        return jsonify(result)
        
    except Exception as e:
        logger.error(f"Error in quick thesis check: {e}")
        return jsonify({
            'word_count': 0,
            'has_minimum_length': False,
            'elements_detected': 0,
            'quick_score': 0
        })


@portfolio_bp.route('/api/quick-note', methods=['POST'])
@login_required
@json_errors('Failed to create note')
def quick_add_note():
    """Quick-add a journal entry note from position detail page."""
    data = request.get_json(silent=True) or {}
    company_id = data.get('company_id')
    content = data.get('content', '').strip()
    entry_type = (data.get('entry_type') or '').strip() or 'observation'
    sentiment = data.get('sentiment')

    if not content:
        return json_error('Content is required')

    if not company_id:
        return json_error('Company ID is required')

    company = Company.query.filter_by(
        id=company_id,
        user_id=current_user.id
    ).first()
    if not company:
        return json_not_found('Company')

    tags = extract_tags_from_content(content)

    entry = JournalEntry(
        user_id=current_user.id,
        company_id=company_id,
        content=content,
        entry_type=entry_type,
        sentiment=sentiment if sentiment else None,
        tags=tags if tags else None
    )
    db.session.add(entry)
    db.session.commit()

    return jsonify({
        'success': True,
        'entry': {
            'id': entry.id,
            'content': entry.content,
            'entry_type': entry.entry_type,
            'sentiment': entry.sentiment,
            'created_at': entry.created_at.strftime('%b %d, %Y %H:%M'),
            'tags': entry.tags or []
        }
    })


@portfolio_bp.route('/api/notes/<int:company_id>')
@login_required
def get_company_notes(company_id):
    """Paginated notes for a company. Supports offset-based loading and search."""
    company = Company.query.filter_by(
        id=company_id,
        user_id=current_user.id
    ).first()
    if not company:
        return json_not_found('Company')

    offset = request.args.get('offset', 0, type=int)
    limit = request.args.get('limit', 10, type=int)
    limit = min(limit, 50)  # cap at 50
    search = request.args.get('q', '').strip()

    # Findings (red/green flags, must-exit) are journal entries with their own section
    query = JournalEntry.query.filter_by(
        user_id=current_user.id,
        company_id=company_id
    ).filter(JournalEntry.entry_type.notin_(FINDING_TYPES)).order_by(JournalEntry.created_at.desc())

    if search:
        query = query.filter(
            db.or_(
                JournalEntry.content.ilike(f'%{search}%'),
                JournalEntry.tags.cast(db.Text).ilike(f'%{search}%')
            )
        )

    total = query.count()
    entries = query.offset(offset).limit(limit).all()

    return jsonify({
        'success': True,
        'entries': [{
            'id': e.id,
            'content': e.content,
            'content_html': blocknote_to_html(e.content),
            'entry_type': e.entry_type,
            'sentiment': e.sentiment,
            'created_at': e.created_at.strftime('%b %d, %Y'),
            'tags': e.tags or []
        } for e in entries],
        'total': total,
        'offset': offset,
        'has_more': (offset + limit) < total
    })


@portfolio_bp.route('/api/refresh-position/<int:company_id>', methods=['POST'])
@login_required
def refresh_position_price(company_id):
    """Refresh price for a single position. Returns updated data for live table update."""
    position = PortfolioPosition.query.filter_by(
        user_id=current_user.id,
        company_id=company_id,
        is_active=True
    ).first()

    if not position:
        return jsonify({'success': False, 'error': 'Position not found'}), 404

    success = PriceService.update_position_price(position, force=True)

    if not success:
        return jsonify({'success': False, 'error': f'Failed to fetch price for {position.company.ticker_symbol}'})

    return jsonify({
        'success': True,
        'position': _serialize_position(position, position_return(position)),
    })


@portfolio_bp.route('/api/refresh-positions', methods=['POST'])
@login_required
def refresh_positions_batch():
    """Batch refresh prices for stale positions. Single yfinance call instead of N."""
    try:
        results = PriceService.update_all_positions_batch(current_user.id)
    except Exception as e:
        logger.error("Batch price refresh failed: %s", e)
        return jsonify({'success': False, 'error': 'Something went wrong. Please try again.'}), 500

    # Return updated position data for all active positions
    positions = PortfolioPosition.query.filter_by(
        user_id=current_user.id,
        is_active=True
    ).all()
    returns = position_returns(positions)

    return jsonify({
        'success': True,
        'updated': results['updated'],
        'skipped': results['skipped'],
        'failed': results.get('failed', 0),
        'positions': [_serialize_position(p, returns.get(p.company_id)) for p in positions],
    })


def _serialize_position(position, measured):
    """Serialize a position for JSON API responses.

    ``gain_loss``/``gain_loss_pct`` are the lifetime return (see position_returns);
    ``unrealized_*`` cover only the shares still held, for the position page's
    Unrealized P&L tile.
    """
    return {
        'company_id': position.company_id,
        'ticker': position.company.ticker_symbol,
        'name': position.company.name,
        'shares': float(position.total_shares) if position.total_shares else 0,
        'avg_cost': float(round(position.average_cost_basis_base or position.average_cost_basis, 2)) if (position.average_cost_basis_base or position.average_cost_basis) else None,
        'current_price': float(round(position.current_price, 2)) if position.current_price else None,
        'current_price_base': float(round(position.current_price_base, 2)) if position.current_price_base else None,
        'current_value': float(round(position.current_value)) if position.current_value else None,
        **holding_return_fields(measured),
        'unrealized_gain_loss': float(position.unrealized_gain_loss) if position.unrealized_gain_loss is not None else None,
        'unrealized_gain_loss_pct': float(position.unrealized_gain_loss_pct) if position.unrealized_gain_loss_pct is not None else None,
        'total_dividends': float(position.total_dividends or 0),
        'days_held': position.days_held or 0,
        'position_url': url_for('companies.company_detail', company_id=position.company_id),
        'add_tx_url': url_for('portfolio.add_transaction', company_id=position.company_id),
    }


@portfolio_bp.route('/api/company-intelligence/<int:company_id>')
@login_required
@json_errors('Failed to fetch market data')
def get_company_intelligence(company_id):
    """
    Fetch live valuation metrics for a company (PE, EPS, price).
    Used by the Investment Intelligence Panel on Add Transaction page.

    Response JSON:
        {
            "success": true,
            "data": {
                "ticker": "AAPL",
                "pe_ratio": 28.5,
                "eps_ttm": 6.42,
                "current_price": 183.00,
                "sector": "Technology",
                "currency": "USD",
                "data_unavailable": false
            }
        }
    """
    company = Company.query.filter_by(
        id=company_id,
        user_id=current_user.id
    ).first()

    if not company:
        return json_not_found('Company')

    if not company.ticker_symbol:
        return jsonify({
            'success': False,
            'error': 'Company has no ticker symbol'
        }), 400

    service = FinancialDataService()
    metrics = service.get_valuation_metrics(company.ticker_symbol)

    if not metrics:
        return jsonify({
            'success': True,
            'data': {
                'ticker': company.ticker_symbol,
                'pe_ratio': None,
                'eps_ttm': None,
                'current_price': None,
                'sector': company.sector.display_name if company.sector else None,
                'currency': company.reporting_currency or CurrencyService.detect_currency_from_ticker(company.ticker_symbol),
                'data_unavailable': True
            }
        })

    return jsonify({
        'success': True,
        'data': {
            'ticker': company.ticker_symbol,
            'pe_ratio': metrics['pe_ratio'],
            'eps_ttm': metrics['eps_ttm'],
            'current_price': metrics['current_price'],
            'sector': metrics['sector'] or (company.sector.display_name if company.sector else None),
            'currency': metrics['currency'],
            'data_unavailable': False
        }
    })
