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
Project Data Routes Module

This module handles all routes related to project content and data including:
- Viewing project notes and summaries
- Saving project decisions
- Updating investment thesis
"""

import traceback
from flask import render_template, request, redirect, url_for, flash, jsonify, current_app
from flask_login import current_user, login_required
from app import db
from app.models import ResearchProject, ChecklistAnalysis, JournalEntry
from app.models.research import RESEARCH_DECISIONS
from app.models.research import FreeResearchQuestion
from app.research_workflow import research_workflow_bp
from app.utils.time_utils import now_utc
from app.utils.response_utils import json_success, json_error, json_unauthorized
from app.utils.decorators import json_errors
from app.utils.auth_utils import owned_or_404
from app.services.export_service import resolve_checklist_id
from app.services.research_quality import calculate_research_quality
from app.services.findings import finding_entries
from app.features import user_has_feature
from app.services.intents import buy as buy_intents
from app.services.intents.core import IntentError
from app.services.watchlist_targets import clear_target


def _apply_completion_status(project):
    """Mark a project completed, unless it was killed.

    A killed project is already finished. Overwriting its status with
    'completed' erases the kill -- the project keeps its kill_reason while no
    longer reading as killed anywhere.
    """
    if project.status == 'killed':
        return
    if project.status != 'completed':
        project.status = 'completed'
        project.completed_at = now_utc()


@research_workflow_bp.route('/projects/<int:project_id>/summary')
@login_required
def project_summary(project_id):
    """Show summary and decision page for completed project"""
    project = owned_or_404(ResearchProject, project_id)

    # Compile all notes with step metadata
    all_notes = []
    checklist_analyses = {}  # Map step_index -> analysis_id

    for step_index_str, notes in (project.step_notes or {}).items():
        step_index = int(step_index_str)
        step = project.get_step(step_index)
        if step and notes:
            all_notes.append({
                'step_index': step_index,
                'step_name': step.get('name', f'Step {step_index + 1}'),
                'step_type': step.get('type', 'research'),
                'notes': notes
            })

            # Find checklist analysis if this is a checklist step
            if step.get('type') == 'checklist' and project.company_id:
                checklist_id = resolve_checklist_id(project, step_index, step)
                if checklist_id:
                    analysis = ChecklistAnalysis.query.filter_by(
                        user_id=current_user.id,
                        checklist_id=checklist_id,
                        company_id=project.company_id
                    ).order_by(ChecklistAnalysis.start_date.desc()).first()
                    if analysis:
                        checklist_analyses[step_index] = analysis.id

    # Sort by step index
    all_notes.sort(key=lambda x: x['step_index'])

    # Load free research questions for free_research steps
    free_research_questions = {}
    for note in all_notes:
        if note['step_type'] == 'free_research':
            questions = FreeResearchQuestion.query.filter_by(
                project_id=project_id,
                step_index=note['step_index']
            ).order_by(FreeResearchQuestion.order_index).all()
            free_research_questions[note['step_index']] = questions

    # ═══════════════════════════════════════════════════════════════
    # RESEARCH QUALITY SCORE CALCULATION
    # ═══════════════════════════════════════════════════════════════
    quality_score = None
    try:
        quality_score = calculate_research_quality(research_project_id=project.id)
    except Exception as e:
        print(f"[AI] ✗ Error calculating quality score: {e}")
        print(traceback.format_exc())
    # ═══════════════════════════════════════════════════════════════

    findings = (finding_entries(project.user_id, project.company_id)
                if project.company_id else [])

    buy_plan = None
    if project.company_id and user_has_feature(current_user, 'portfolio_intelligence'):
        today = now_utc().date()
        live = buy_intents.live_for(current_user.id, [project.company_id]).get(project.company_id)
        own = buy_intents.last_for_project(current_user.id, project.id)
        from_here = live is not None and live.research_project_id == project.id
        buy_plan = {
            'live_summary': buy_intents.company_summary(current_user.id, project.company_id) if live else None,
            # A pass closes any live plan; a move to the watchlist only this research's, while nothing is bought
            'pass_closes': live is not None,
            'watchlist_closes': from_here and not live.filled_pct and project.decision != 'watchlist',
            # This research's plan has ended: said above the (optional) sizing step, offered again
            'closed_note': buy_intents.closed_note(own) if live is None and own is not None else None,
            'sizing': buy_intents.sizing_context(
                current_user.id, project.company_id, today, 'summaryBuyPlan',
                price_url=url_for('research_workflow.watch_metrics', project_id=project.id)
                if project.company and project.company.ticker_symbol else None),
        }

    return render_template('project_summary.html',
                          buy_plan=buy_plan,
                          title=f"Summary: {project.subject_display_name}",
                          project=project,
                          findings=findings,
                          all_notes=all_notes,
                          checklist_analyses=checklist_analyses,
                          free_research_questions=free_research_questions,
                          quality_score=quality_score)


@research_workflow_bp.route('/projects/<int:project_id>/save-decision', methods=['POST'])
@login_required
def save_project_decision(project_id):
    """Save investment decision for a project (supports both form and AJAX)"""
    project = ResearchProject.query.get_or_404(project_id)

    if project.user_id != current_user.id:
        if request.headers.get('Content-Type') == 'application/x-www-form-urlencoded':
            return json_unauthorized('Access denied')
        flash('Access denied', 'error')
        return redirect(url_for('research_workflow.my_projects'))

    try:
        # Get form data (works for both form and AJAX)
        project.last_worked_at = now_utc()
        decision = request.form.get('decision')  # invest, pass, watchlist
        confidence = request.form.get('confidence') or request.form.get('decision_confidence')
        decision_confidence = int(confidence) if confidence else None

        # Validate decision
        if decision not in RESEARCH_DECISIONS:
            if request.headers.get('Content-Type') == 'application/x-www-form-urlencoded':
                return json_error('Invalid decision type')
            flash('Invalid decision type', 'error')
            return redirect(url_for('research_workflow.project_summary', project_id=project_id))

        # Update project
        previous = (project.decision, project.decision_confidence, project.decision_notes)
        project.decision = decision
        project.decision_confidence = decision_confidence
        # Only a form that carries the notes field may change the notes, so a
        # caller posting just a decision doesn't wipe them.
        if 'decision_notes' in request.form:
            project.decision_notes = request.form['decision_notes'].strip() or None
        project.decision_date = now_utc()

        # Clear mid-research watchlist fields when making a final decision
        if decision != 'watchlist':
            project.watch_reason = None
            project.watch_notes = None
            clear_target(project)
        elif previous[0] != 'watchlist':
            # Coming (back) onto the watchlist: never revive an old target or its hit.
            clear_target(project)

        # Mark as completed if not already
        _apply_completion_status(project)

        # Auto-log decision to company journal. Only a change of decision,
        # confidence or notes is logged: re-saving the same conclusion would just
        # repeat the entry.
        current = (decision, decision_confidence, project.decision_notes)
        if project.company_id and current != previous:
            decision_config = {
                'invest': ('Decision: Invest', 'bullish', ['invest-decision', 'investment-action']),
                'pass': ('Decision: Pass', 'bearish', ['pass-decision', 'investment-action']),
                'watchlist': ('Decision: Watchlist', 'neutral', ['watchlist-decision', 'investment-action']),
            }
            title, sentiment, tags = decision_config[decision]
            company_name = project.company.name if project.company else project.project_name
            content_parts = [f'{decision.title()} decision for {company_name}.']
            if project.decision_notes:
                content_parts.append(f'\n\n{project.decision_notes}')
            if decision_confidence:
                content_parts.append(f'\n\nConfidence: {decision_confidence}/10')
            db.session.add(JournalEntry(
                user_id=current_user.id,
                company_id=project.company_id,
                project_id=project.id,
                title=title,
                entry_type='investment_action',
                content=''.join(content_parts),
                sentiment=sentiment,
                conviction_level=decision_confidence,
                tags=tags,
                source='research_workflow',
            ))

        try:
            plan = buy_intents.on_research_decision(
                project, previous[0], request.form.to_dict(), now_utc(),
                can_create=user_has_feature(current_user, 'portfolio_intelligence'))
        except IntentError as e:
            db.session.rollback()
            if request.headers.get('Content-Type') == 'application/x-www-form-urlencoded':
                return json_error(str(e))
            flash(str(e), 'error')
            return redirect(url_for('research_workflow.project_summary', project_id=project_id))

        db.session.commit()

        # AJAX response
        if request.headers.get('Content-Type') == 'application/x-www-form-urlencoded':
            return jsonify({
                'success': True,
                'decision': decision,
                'message': f'Decision saved: {decision.title()}'
            })

        # Traditional form submission - redirect with flash
        if decision == 'invest':
            flash(f'Decision recorded: Investing in {project.subject_display_name}! 🎯', 'success')
            if plan is not None:
                flash('Buy plan saved. Record each purchase as you make it.', 'info')
            if project.company_id:
                flash('Add a transaction to start tracking your investment.', 'info')
                return redirect(url_for('portfolio.add_transaction', company_id=project.company_id))
        elif decision == 'pass':
            flash(f'Decision recorded: Passing on {project.subject_display_name}. Good discipline! 💪', 'info')
        else:
            flash(f'Decision recorded: {project.subject_display_name} added to watchlist. 👀', 'info')

        return redirect(url_for('research_workflow.my_projects'))

    except Exception:
        current_app.logger.exception('Error saving decision')
        db.session.rollback()
        if request.headers.get('Content-Type') == 'application/x-www-form-urlencoded':
            return json_error('Something went wrong. Please try again.', status_code=500)
        flash('Error saving decision. Please try again.', 'error')
        return redirect(url_for('research_workflow.project_summary', project_id=project_id))


@research_workflow_bp.route('/projects/<int:project_id>/update-summary', methods=['POST'])
@login_required
@json_errors
def update_summary(project_id):
    """Update the project summary"""
    project = owned_or_404(ResearchProject, project_id)

    data = request.get_json(silent=True) or {}
    summary = data.get('summary', '').strip()

    project.summary = summary
    project.last_worked_at = now_utc()
    db.session.commit()

    return json_success('Summary updated')
