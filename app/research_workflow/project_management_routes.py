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
Project Management Routes Module

This module handles the unified Company Research page and project management including:
- Unified Company Research dashboard (Active Research, Watchlist, Too Hard)
- Project state management (pause, resume, delete)
- Legacy route redirects for removed sub-pages
"""

import json
from flask import render_template, request, redirect, url_for, flash, current_app, jsonify
from flask_login import current_user, login_required
from app import db
from app.models import ResearchProject, ResearchSettings, Company, ResearchLog, JournalEntry, IdeaPipeline
from app.research_workflow import research_workflow_bp
from app.utils.time_utils import now_utc
from app.utils.auth_utils import owned_or_404
from app.services.too_hard_service import TooHardBasketService, overall_filter_rate
from app.services.research_priority import ResearchPriorityService
from app.features import user_has_feature
from app.services.intents import buy as buy_intents
from app.services.watchlist_targets import active_hits, alert_item, near_target_pct, target_status


def _html_safe_json(data):
    """`json.dumps` output that gets embedded straight into a `<script>`
    block via `|safe` (as every `*_data_json` blob is, in
    projects_dashboard.html) does not escape '<', '>' or '&'. A free-typed
    value -- a kill reason, a company name -- containing the literal text
    '</script>' would close that block early and let the rest run as markup. Escaping those three
    characters as unicode escapes (what Flask's own `tojson` filter does)
    closes that without touching how the JSON parses on the other side.
    """
    return (json.dumps(data)
            .replace('<', '\\u003c')
            .replace('>', '\\u003e')
            .replace('&', '\\u0026'))


@research_workflow_bp.route('/my-projects')
@login_required
def my_projects():
    """Unified Company Research page — Active Research, Watchlist, Too Hard"""

    # --- Active Research (active + paused, excluding watchlisted) ---
    active_projects = current_user.research_projects.filter(
        ResearchProject.status.in_(['active', 'paused']),
        db.or_(ResearchProject.decision.is_(None), ResearchProject.decision != 'watchlist')
    ).order_by(ResearchProject.last_worked_at.desc()).all()

    # Score and rank active projects
    ranked_scores = ResearchPriorityService.rank_projects(current_user)
    score_by_project_id = {s.project.id: s for s in ranked_scores}

    active_data = []
    for p in active_projects:
        active_data.append({
            'id': p.id,
            'company_name': p.subject_display_name,
            'ticker': p.company.ticker_symbol if p.company else '',
            'template_name': p.template.name if p.template else 'Custom',
            'progress': p.progress_percentage,
            'status': p.status,
            'last_worked': p.last_worked_at.isoformat() if p.last_worked_at else None,
            'hours_spent': round(p.total_hours_spent or 0, 1),
            'is_overdue': p.is_overdue,
            'company_id': p.company_id,
            'dashboard_url': url_for('research_workflow.project_dashboard', project_id=p.id),
            'priority_score': round(score_by_project_id[p.id].total, 1) if p.id in score_by_project_id else 0,
            'priority_label': score_by_project_id[p.id].label if p.id in score_by_project_id else '',
            'days_idle': score_by_project_id[p.id].days_idle if p.id in score_by_project_id else 0,
            'staleness_tier': score_by_project_id[p.id].staleness_tier if p.id in score_by_project_id else 0,
            'mark_too_hard_url': url_for('research_workflow.mark_too_hard', project_id=p.id),
        })

    # Sort by priority score by default
    sort_by = request.args.get('sort', 'priority')
    if sort_by == 'priority':
        active_data.sort(key=lambda x: x['priority_score'], reverse=True)
    elif sort_by == 'last_worked':
        active_data.sort(key=lambda x: x['last_worked'] or '', reverse=True)
    elif sort_by == 'progress':
        active_data.sort(key=lambda x: x['progress'], reverse=True)

    # --- Build alerts for the header alerts strip ---
    settings = ResearchSettings.get_or_create(current_user.id)
    active_count = len([p for p in active_data if p['status'] == 'active'])
    alerts = []

    # Staleness Tier 2 nudges (sorted by days_idle desc -- most urgent first)
    tier2_projects = sorted(
        [p for p in active_data if p['staleness_tier'] == 2],
        key=lambda x: x['days_idle'],
        reverse=True,
    )
    for p in tier2_projects:
        alerts.append({
            'type': 'stale_nudge',
            'project_id': p['id'],
            'company_name': p['company_name'],
            'days_idle': p['days_idle'],
            'progress': p['progress'],
            'mark_too_hard_url': p['mark_too_hard_url'],
            'touch_url': url_for('research_workflow.touch_project', project_id=p['id']),
        })

    # Over-limit warning
    if active_count > settings.active_project_limit:
        over_by = active_count - settings.active_project_limit
        alerts.append({
            'type': 'over_limit',
            'active_count': active_count,
            'project_limit': settings.active_project_limit,
            'over_by': over_by,
        })

    # --- Watchlist (favorites not in portfolio + watchlist decisions, including active) ---
    favorite_ids = {c.id for c in current_user.favorites.all()}
    all_user_companies = Company.query.filter_by(user_id=current_user.id).all()
    portfolio_ids = {c.id for c in all_user_companies if c.is_in_portfolio}

    manual_watchlist = [c for c in all_user_companies
                        if c.id in favorite_ids and c.id not in portfolio_ids]

    # Include both completed AND active projects with watchlist decision
    watchlist_projects = current_user.research_projects.filter_by(
        decision='watchlist'
    ).all()
    watchlist_company_ids = {p.company_id for p in watchlist_projects}
    watchlist_project_by_company = {p.company_id: p for p in watchlist_projects}

    WATCH_REASON_LABELS = {
        'valuation_too_high': 'Valuation too high',
        'waiting_for_catalyst': 'Waiting for catalyst',
        'lower_priority': 'Lower priority',
        'other': 'Other',
    }

    near_pct = near_target_pct(current_user.id)
    hits = active_hits(current_user.id)
    hit_ids = {h.id for h in hits}

    def target_fields(project):
        """Target columns of a watchlist row. `project` is None for manual rows."""
        if project is None:
            return {'target_state': 'manual', 'target_metric_label': None, 'target_display': '',
                    'last_display': '', 'fall_needed_pct': None, 'set_target_url': None,
                    'metrics_url': None, 'target_metric': None, 'target_input_value': None,
                    'checked_display': None, 'stale': False}
        status = target_status(project, near_pct)
        fields = {
            'target_state': status['state'],
            'target_metric_label': status['metric_label'],
            'target_display': status['target_display'] if status['metric'] else '',
            'last_display': status['last_display'] if status['last'] is not None else '',
            'fall_needed_pct': round(status['fall_needed_pct'], 1) if status['fall_needed_pct'] is not None else None,
            'checked_display': status['checked_display'],
            'stale': status['stale'],
            'set_target_url': url_for('research_workflow.set_watch_target', project_id=project.id),
            'metrics_url': url_for('research_workflow.watch_metrics', project_id=project.id),
            # Saved target in the modal's input units: billions for market cap / EV.
            'target_metric': status['metric'],
            'target_input_value': (
                float(status['target'] if status['metric'] == 'price' else status['target'] / 10 ** 9)
                if status['target'] is not None else None
            ),
        }
        if project.id in hit_ids:
            fields['dismiss_url'] = url_for('research_workflow.dismiss_watch_target', project_id=project.id)
        return fields

    watchlist_data = []
    seen_ids = set()

    for c in manual_watchlist:
        seen_ids.add(c.id)
        wp = watchlist_project_by_company.get(c.id)
        source = 'Research Decision' if c.id in watchlist_company_ids else 'Manual Add'
        watchlist_data.append({
            'company_id': c.id,
            'company_name': c.name,
            'ticker': c.ticker_symbol or '',
            'sector': c.sector.name if c.sector else 'N/A',
            'source': source,
            'research_status': wp.status if wp else '',
            'watch_reason': WATCH_REASON_LABELS.get(wp.watch_reason, '') if wp else '',
            'progress': wp.progress_percentage if wp and wp.status == 'active' else None,
            'company_url': url_for('companies.company_detail', company_id=c.id),
            'project_url': url_for('research_workflow.project_dashboard', project_id=wp.id) if wp else None,
            'project_id': wp.id if wp else None,
            **target_fields(wp),
        })

    for p in watchlist_projects:
        if p.company_id and p.company_id not in seen_ids:
            c = p.company
            if c:
                seen_ids.add(c.id)
                watchlist_data.append({
                    'company_id': c.id,
                    'company_name': c.name,
                    'ticker': c.ticker_symbol or '',
                    'sector': c.sector.name if c.sector else 'N/A',
                    'source': 'Research Decision',
                    'research_status': p.status,
                    'watch_reason': WATCH_REASON_LABELS.get(p.watch_reason, ''),
                    'progress': p.progress_percentage if p.status == 'active' else None,
                    'company_url': url_for('companies.company_detail', company_id=c.id),
                    'project_url': url_for('research_workflow.project_dashboard', project_id=p.id),
                    'project_id': p.id,
                    **target_fields(p),
                })

    # Buy plan column: a target with an amount is a plan; a target alone offers to add one.
    plan_cells = (buy_intents.watchlist_cells(current_user.id, [r['company_id'] for r in watchlist_data],
                                              now_utc().date())
                  if user_has_feature(current_user, 'portfolio_intelligence') else {})
    for row in watchlist_data:
        cell = plan_cells.get(row['company_id'])
        if cell is not None and cell['buy_plan_project_id'] != row['project_id']:
            # A plan from Decide to add or another project: the target modal must not offer to replace it
            cell = dict(cell, buy_plan_amount=None)
        if cell is None:
            cell = {'buy_plan_state': 'target_only' if row['target_state'] in ('hit', 'near', 'far', 'unchecked')
                    else 'none', 'buy_plan_text': '', 'buy_plan_amount': None}
        row.update(cell)
        row['buy_url'] = url_for('portfolio.add_transaction', company_id=row['company_id'], type='BUY')

    # Hits first, then nearest to target, then unchecked (or uncheckable: no ticker),
    # no target, manual rows.
    def watchlist_order(row):
        state = row['target_state']
        if state == 'hit':
            return (0, 0)
        if state in ('near', 'far'):
            return (1, row['fall_needed_pct'] if row['fall_needed_pct'] is not None else float('inf'))
        return ({'unchecked': 2, 'no_ticker': 2, 'none': 3}.get(state, 4), 0)

    watchlist_data.sort(key=watchlist_order)

    hit_alerts = []
    for p in hits:
        item = alert_item(p, near_pct)
        hit_alerts.append({
            'type': 'watchlist_target_hit',
            'project_id': p.id,
            **{k: item[k] for k in ('company_name', 'metric_label', 'last_display',
                                    'target_display', 'project_url', 'dismiss_url',
                                    'recovered', 'hit_date_display')},
        })
    alerts = hit_alerts + alerts

    # --- Too Hard / Passed ---
    all_too_hard_items = TooHardBasketService.get_all_too_hard_companies(current_user.id, {})
    too_hard_data = []
    for item in all_too_hard_items:
        if item.source_type == 'ResearchProject' and item.source_id:
            company_url = url_for('research_workflow.project_dashboard', project_id=item.source_id)
        elif item.company_id:
            company_url = url_for('companies.company_detail', company_id=item.company_id)
        else:
            company_url = None
        too_hard_data.append({
            'company_name': item.company_name,
            'ticker': item.ticker or '',
            'sector': item.sector or 'N/A',
            'rejection_stage': item.rejection_stage,
            'rejection_stage_label': item.rejection_stage.replace('_', ' ').title(),
            'time_invested': round(item.time_invested_hours, 1),
            'reason': item.reason or '',
            'rejection_date': item.rejection_date.isoformat() if item.rejection_date else None,
            'within_coc': item.within_coc or '',
            'company_id': item.company_id,
            'company_url': company_url,
        })

    # --- Invested (completed research with invest decision) ---
    invested_projects = current_user.research_projects.filter_by(
        status='completed', decision='invest'
    ).order_by(ResearchProject.completed_at.desc()).all()

    invested_data = []
    for p in invested_projects:
        invested_data.append({
            'id': p.id,
            'company_name': p.subject_display_name,
            'ticker': p.company.ticker_symbol if p.company else '',
            'template_name': p.template.name if p.template else 'Custom',
            'hours_spent': round(p.total_hours_spent or 0, 1),
            'completed_at': p.completed_at.isoformat() if p.completed_at else None,
            'confidence': p.decision_confidence,
            'company_id': p.company_id,
            'summary_url': url_for('research_workflow.project_summary', project_id=p.id),
            'company_url': url_for('companies.company_detail', company_id=p.company_id) if p.company_id else None,
        })

    # --- Metrics ---
    paused_count = len([p for p in active_data if p['status'] == 'paused'])
    all_projects = current_user.research_projects.all()
    total_time = sum(p.total_hours_spent or 0 for p in all_projects)

    invest_count = sum(1 for p in all_projects if p.decision == 'invest')
    # Every rejection at any stage (kill checklist and research passes) against invest decisions
    filter_rate = overall_filter_rate(len(too_hard_data), invest_count)

    # --- Pipeline (sidebar) ---
    idea_count = IdeaPipeline.query.filter_by(user_id=current_user.id, status='inbox').count()
    total_companies_researched = len(active_data) + len(watchlist_data) + len(too_hard_data) + invest_count
    avg_time = round(total_time / total_companies_researched, 1) if total_companies_researched > 0 else 0
    invest_rate = round((invest_count / total_companies_researched) * 100, 1) if total_companies_researched > 0 else 0

    return render_template('projects_dashboard.html',
                          title="Company Research",
                          active_data=active_data,
                          active_data_json=_html_safe_json(active_data),
                          watchlist_data=watchlist_data,
                          watchlist_data_json=_html_safe_json(watchlist_data),
                          too_hard_data=too_hard_data,
                          too_hard_data_json=_html_safe_json(too_hard_data),
                          invested_data=invested_data,
                          invested_data_json=_html_safe_json(invested_data),
                          metrics={
                              'active_count': active_count,
                              'paused_count': paused_count,
                              'watchlist_count': len(watchlist_data),
                              'targets_hit_count': len(hits),
                              'too_hard_count': len(too_hard_data),
                              'filter_rate': filter_rate,
                              'total_time': round(total_time, 1),
                              'project_limit': settings.active_project_limit,
                          },
                          alerts=alerts,
                          alerts_json=_html_safe_json(alerts),
                          pipeline={
                              'idea_count': idea_count,
                              'active_count': active_count + paused_count,
                              'watchlist_count': len(watchlist_data),
                              'passed_count': len(too_hard_data),
                              'invested_count': invest_count,
                          },
                          quick_stats={
                              'total_time': round(total_time, 1),
                              'avg_time': avg_time,
                              'invested_count': invest_count,
                              'invest_rate': invest_rate,
                          },
                          current_sort=sort_by)


@research_workflow_bp.route('/projects/<int:project_id>/delete', methods=['POST'])
@login_required
def delete_research_project(project_id):
    """Delete a research project"""
    project = owned_or_404(ResearchProject, project_id)

    # Prevent deletion of completed projects with successful outcomes
    if project.status == 'completed' and project.decision in ['invest', 'pass']:
        flash('Cannot delete completed projects with investment decisions', 'error')
        return redirect(url_for('research_workflow.my_projects'))

    try:
        project_name = project.subject_display_name or "project"

        # If project is linked to an idea, we must handle its dependencies before deleting the idea itself.
        if project.idea:
            idea_to_delete = project.idea
            ResearchLog.query.filter_by(idea_id=idea_to_delete.id).delete(synchronize_session=False)
            JournalEntry.query.filter_by(idea_id=idea_to_delete.id).update({'idea_id': None}, synchronize_session=False)
            db.session.delete(idea_to_delete)

        # Clean up journal_entry references to this project
        JournalEntry.query.filter_by(project_id=project.id).update({'project_id': None}, synchronize_session=False)
        db.session.delete(project)
        db.session.commit()

        flash(f'Research project "{project_name}" has been deleted successfully.', 'success')
    except Exception as e:
        db.session.rollback()
        current_app.logger.error(f"Error deleting research project {project_id}: {str(e)}")
        # Provide a more specific error message if it's a foreign key violation
        if 'ForeignKeyViolation' in str(e):
             flash('Error deleting project: Could not remove related records. Please check for dependencies in other parts of the application.', 'error')
        else:
             flash(f'An unexpected error occurred while deleting the project.', 'error')

    return redirect(url_for('research_workflow.my_projects'))


@research_workflow_bp.route('/projects/<int:project_id>/touch', methods=['POST'])
@login_required
def touch_project(project_id):
    """Reset the idle clock — user acknowledged the staleness nudge."""
    project = owned_or_404(ResearchProject, project_id)

    project.last_worked_at = now_utc()
    db.session.commit()

    return jsonify({'ok': True})


@research_workflow_bp.route('/projects/<int:project_id>/pin', methods=['POST'])
@login_required
def pin_project(project_id):
    """Pin a project as the current research focus, overriding algorithmic selection."""
    project = owned_or_404(ResearchProject, project_id)

    if project.status != 'active':
        flash('Only active projects can be pinned as focus', 'warning')
        return redirect(url_for('research_workflow.project_dashboard', project_id=project_id))

    settings = ResearchSettings.get_or_create(current_user.id)

    # Toggle: unpin if already pinned, otherwise pin
    if settings.pinned_project_id == project_id:
        settings.pinned_project_id = None
        db.session.commit()
        flash(f'Unpinned {project.subject_display_name}. Focus will be chosen automatically.', 'info')
    else:
        settings.pinned_project_id = project_id
        db.session.commit()
        flash(f'Pinned {project.subject_display_name} as your research focus.', 'success')

    return redirect(url_for('research_workflow.project_dashboard', project_id=project_id))
