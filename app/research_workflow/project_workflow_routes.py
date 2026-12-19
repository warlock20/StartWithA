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
Project Workflow Execution Routes Module

This module handles all routes related to executing research project workflows:
- Starting projects
- Viewing project dashboard
- Executing workflow steps
- Completing steps
- Completing research (checklist) steps
- Skipping steps
- Returning from checklist execution
"""

import copy
from flask import render_template, request, redirect, url_for, flash, session as flask_session, current_app
from flask_login import current_user, login_required
from app import db
from app.models import (ResearchTemplate, ResearchProject, ResearchSettings, WorkSession,
                       Company, Checklist, KillChecklist, IdeaPipeline,
                       ChecklistAnalysis, ChecklistAnswer, ThesisEvolution, JournalEntry)
from app.models.research import WATCH_REASONS
from app.models.research_reopening import ResearchReopening
from app.research_workflow import research_workflow_bp
from app.analytics.utils import log_research_activity
from app.utils.time_utils import now_utc, ensure_timezone_aware, format_for_javascript
from app.utils.response_utils import json_success, json_error
from app.utils.decorators import json_errors
from app.utils.auth_utils import owned_or_404
from app.research_workflow.checklist_check_routes import get_all_ordered_items_for_checklist
from app.research_workflow.session_routes import (
    finalize_session, update_project_time, complete_project_step,
    advance_or_complete_project, close_open_step_sessions,
)
from app.services.checklist_step_resolver import (
    fill_template_blank, owned_checklist, record_step_override,
    resolve_step_checklist, template_step,
)
from app.services.export_service import resolve_checklist_id
from app.services.sector_service import SectorService
from app.services.company_state import company_state
from app.services.findings import finding_entries
from decimal import Decimal
from app.models.research import WATCH_TARGET_METRICS, WATCH_TARGET_METRIC_LABELS
from app.services.currency_service import CurrencyService
from app.services.financial_data import FinancialDataService
from app.services.watchlist_targets import (
    clear_target, format_watch_value, parse_target_value, set_target,
)
from app.features import user_has_feature
from app.services.intents import buy as buy_intents
from app.services.intents.core import IntentError
from app.services.research_reopen_service import ReopenNotAllowed, ResearchReopenService
from sqlalchemy.orm.attributes import flag_modified
import json
import logging

logger = logging.getLogger(__name__)

# Import helper function from helpers module
from app.research_workflow.helpers import build_workflow_steps_from_form, collect_research_session_summary


@research_workflow_bp.route('/projects/start', methods=['POST'])
@login_required
def start_project():
    """Start a new research project for a company using a template"""
    template_id = request.form.get('template_id', type=int)
    company_id = request.form.get('company_id', type=int)

    # Validate inputs
    if not template_id:
        flash('Template selection is required', 'error')
        return redirect(request.referrer or url_for('research_workflow.template_list'))

    if not company_id:
        flash('Company selection is required', 'error')
        return redirect(request.referrer or url_for('research_workflow.template_list'))

    # Verify template ownership
    template = owned_or_404(ResearchTemplate, template_id)

    # Get company
    company = owned_or_404(Company, company_id)

    # ENFORCE CONSTRAINT: ONE RESEARCH PROJECT PER COMPANY (regardless of
    # template or status). Filtering to active/paused let a completed or
    # killed project through to an insert that violates
    # uq_research_project_user_company.
    existing_project = ResearchProject.query.filter_by(
        user_id=current_user.id,
        company_id=company_id
    ).first()

    if existing_project:
        state = company_state(current_user.id, company_id)
        if state.is_dead:
            flash(f'{company.name} was passed on earlier. Reopen it to continue research.', 'warning')
            return redirect(url_for('companies.company_detail', company_id=company_id)
                            + '#research/summary')
        if existing_project.status == 'paused':
            flash(f'You have a paused research project for {company.name}. Resume it or delete it to start a new one.', 'warning')
        else:
            flash(f'You already have a research project for {company.name}. Only one project per company is allowed.', 'info')
        return redirect(url_for('research_workflow.project_dashboard', project_id=existing_project.id))

    # Create new project
    project = ResearchProject(
        researcher=current_user,
        template=template,
        company=company,
        project_name=f"{company.name} - {template.name}",
        status='active',
        workflow_snapshot=copy.deepcopy(template.workflow_steps)
    )

    # If this came from an idea pipeline, link it
    idea_id = request.form.get('idea_id', type=int)
    if idea_id:
        idea = IdeaPipeline.query.get(idea_id)
        if idea and idea.user_id == current_user.id:
            project.idea = idea
            project.investment_thesis = idea.thesis_summary

    try:
        db.session.add(project)
        db.session.commit()
        log_research_activity(
            current_user.id,
            'research_started',
            company_id=company.id if company else None,
            project_id=project.id
        )
        flash(f'Research project started for {company.name}!', 'success')
        return redirect(url_for('research_workflow.project_dashboard', project_id=project.id))
    except Exception:
        current_app.logger.exception('Error starting project')
        db.session.rollback()
        flash('Error starting project. Please try again.', 'error')
        return redirect(request.referrer or url_for('research_workflow.my_projects'))


@research_workflow_bp.route('/projects/<int:project_id>')
@login_required
def project_dashboard(project_id):
    """Main dashboard for a research project"""
    project = owned_or_404(ResearchProject, project_id)

    # Update last_worked_at timestamp when user views the dashboard
    #project.last_worked_at = now_utc()
    #db.session.commit()

    # Get recent work sessions
    recent_sessions = project.work_sessions.order_by(
        WorkSession.start_time.desc()
    ).limit(5).all()

    # Calculate time spent per step
    time_breakdown = {}
    for step_index, minutes in (project.time_per_step or {}).items():
        step = project.get_step(int(step_index))
        if step:
            time_breakdown[step['name']] = minutes

    # Get next steps
    next_steps = []
    if project.workflow_steps:
        for i, step in enumerate(project.workflow_steps):
            if i not in project.completed_steps:
                next_steps.append(step)
                if len(next_steps) >= 3:  # Show next 3 upcoming steps
                    break

    # Get latest research session for the company (for checklist analysis button)
    latest_research_session = None
    if project.company_id:
        latest_research_session = ChecklistAnalysis.query.filter_by(
            company_id=project.company_id,
            user_id=current_user.id,
            status='completed'
        ).order_by(ChecklistAnalysis.start_date.desc()).first()

    # Calculate days since last work using proper timezone handling
    days_since_last_work = None
    if project.last_worked_at:
        last_worked_aware = ensure_timezone_aware(project.last_worked_at)
        current_time = now_utc()
        days_since_last_work = (current_time - last_worked_aware).days

    # Get checklist analysis IDs for completed checklist steps
    checklist_analyses = {}
    if project.workflow_steps:
        for step_index in project.completed_steps:
            if step_index < len(project.workflow_steps):
                step = project.workflow_steps[step_index]
                if step.get('type') == 'checklist':
                    checklist_id = resolve_checklist_id(project, step_index, step)
                    if checklist_id:
                        analysis = ChecklistAnalysis.query.filter_by(
                            user_id=current_user.id,
                            checklist_id=checklist_id,
                            company_id=project.company_id
                        ).order_by(ChecklistAnalysis.start_date.desc()).first()
                        if analysis:
                            checklist_analyses[step_index] = analysis.id

    # Check if this project is pinned as focus
    settings = ResearchSettings.get_or_create(current_user.id)
    is_pinned = settings.pinned_project_id == project.id

    # Scoped by company, not project: _reopen_idea and _reopen_sweep write
    # their ResearchReopening row before any project exists, so project_id
    # is NULL on those rows and nothing ever backfills it once promotion
    # creates the project. company_id is the durable key across all three
    # kill stages (research/pipeline/sweep), and uq_research_project_user_company
    # makes company<->project 1:1 anyway. The newest one: a company can be
    # reopened more than once, and the latest decision is the one that
    # explains the project's current state.
    reopening = None
    if project.company_id:
        reopening = (ResearchReopening.query
                     .filter_by(company_id=project.company_id, user_id=current_user.id)
                     .order_by(ResearchReopening.reopened_at.desc())
                     .first())

    # The reopen flow, same shapes the company page uses (companies.company_detail):
    # the ladder decides whether this company reads as dead (a killed project,
    # a killed idea or a killed sweep row -- not just decision == 'pass'), and
    # the shared modal partial needs company / prior_reason / prior_notes /
    # reopen_count. A company-less project gets no ladder and no trigger; it
    # keeps the legacy Reactivate form (see reactivate_project for why).
    ladder_state = None
    reopen_count = 0
    if project.company_id:
        ladder_state = company_state(current_user.id, project.company_id)
        reopen_count = ResearchReopening.query.filter_by(
            user_id=current_user.id, company_id=project.company_id).count()

    return render_template('project_dashboard.html',
                          title=f"Research: {project.project_name}",
                          project=project,
                          company=project.company,
                          ladder_state=ladder_state,
                          reopen_count=reopen_count,
                          prior_reason=ladder_state.reason if ladder_state else None,
                          prior_notes=project.too_hard_notes,
                          recent_sessions=recent_sessions,
                          time_breakdown=time_breakdown,
                          next_steps=next_steps,
                          latest_research_session=latest_research_session,
                          days_since_last_work=days_since_last_work,
                          checklist_analyses=checklist_analyses,
                          findings=_project_findings(project),
                          is_pinned=is_pinned,
                          reopening=reopening)


def _project_findings(project):
    """The company's findings, for the findings editor (none without a company)."""
    if not project.company_id:
        return []
    return finding_entries(project.user_id, project.company_id)


@research_workflow_bp.route('/projects/<int:project_id>/execute/<int:step_index>')
@login_required
def execute_step(project_id, step_index):
    """Execute a specific step in the research workflow"""
    project = owned_or_404(ResearchProject, project_id)

    # Get the step details
    step = project.get_step(step_index)
    if not step:
        flash('Invalid step', 'error')
        return redirect(url_for('research_workflow.project_dashboard', project_id=project_id))

    # Check for existing active session for this step
    existing_session = WorkSession.query.filter_by(
        project_id=project_id,
        user_id=current_user.id,
        step_index=step_index,
        end_time=None
    ).first()

    if existing_session:
        # Reuse existing active session
        session = existing_session
    else:
        # Create new session
        session = WorkSession(
            project=project,
            user=current_user,
            step_index=step_index,
            step_name=step['name'],
            start_time=now_utc()
        )
        db.session.add(session)
        db.session.commit()

    # Update project's last_worked_at timestamp when user starts/resumes working on a step
    project.last_worked_at = now_utc()
    db.session.commit()

    # Route to appropriate handler based on step type
    if step['type'] == 'checklist':
        # Handle investment checklist reference - redirect to research session evaluation
        checklist, source = resolve_step_checklist(project, step_index, step, current_user.id)
        if checklist:
            stale_override = (source == 'snapshot'
                              and str(step_index) in (project.step_overrides or {}))
            if source in ('template', 'analysis', 'only_checklist') or stale_override:
                record_step_override(project, step_index, checklist.id)
                if source == 'only_checklist':
                    fill_template_blank(project, step_index, checklist.id, current_user.id)
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    current_app.logger.exception('Error saving resolved checklist for step')
            checklist_id = checklist.id
            # Check if project has a company (required for research sessions)
            if not project.company_id:
                flash('Research project must have a company assigned to use investment checklists. Please assign a company to this project first.', 'error')
                return redirect(url_for('research_workflow.project_dashboard', project_id=project_id))

            # Verify the company still exists in the database
            company = Company.query.get(project.company_id)
            if not company:
                flash(f'The company associated with this project (ID: {project.company_id}) no longer exists. Please update the project.', 'error')
                return redirect(url_for('research_workflow.project_dashboard', project_id=project_id))

            # Check if a research session already exists for this checklist and company
            existing_research_session = ChecklistAnalysis.query.filter_by(
                user_id=current_user.id,
                checklist_id=checklist_id,
                company_id=project.company_id
            ).first()

            if existing_research_session:
                # If session exists and is in progress, find the first unanswered item
                if existing_research_session.status == 'in_progress':
                    all_items = get_all_ordered_items_for_checklist(checklist_id)

                    if all_items:
                        # Find first unanswered item
                        redirect_to_item_id = all_items[0].id  # Default to first item
                        for item in all_items:
                            answer_exists = ChecklistAnswer.query.filter_by(
                                checklist_analysis_id=existing_research_session.id,
                                checklist_item_id=item.id
                            ).first()
                            if not answer_exists:
                                redirect_to_item_id = item.id
                                break

                        # Store research context for potential return
                        flask_session['research_context'] = {
                            'project_id': project_id,
                            'step_index': step_index,
                            'workflow_session_id': session.id if session else None
                        }

                        return redirect(url_for('research_workflow.research_step',
                                              analysis_id=existing_research_session.id,
                                              item_id=redirect_to_item_id))
                    else:
                        flash('Investment checklist has no items to evaluate', 'warning')
                        return redirect(url_for('research_workflow.project_dashboard', project_id=project_id))

                elif existing_research_session.status == 'completed':
                    # Store research context even for completed checklists
                    flask_session['research_context'] = {
                        'project_id': project_id,
                        'step_index': step_index,
                        'workflow_session_id': session.id if session else None
                    }
                    flash('Investment checklist research already completed. Viewing summary.', 'info')
                    return redirect(url_for('research_workflow.view_checklist_session_summary',
                                          analysis_id=existing_research_session.id))
            else:
                # Create new research session
                new_research_session = ChecklistAnalysis(
                    user_id=current_user.id,
                    checklist_id=checklist_id,
                    company_id=project.company_id,
                    status='in_progress'
                )

                try:
                    db.session.add(new_research_session)
                    db.session.commit()

                    # Get first item and redirect to it
                    all_items = get_all_ordered_items_for_checklist(checklist_id)

                    if all_items:
                        # Store research context for potential return
                        flask_session['research_context'] = {
                            'project_id': project_id,
                            'step_index': step_index,
                            'workflow_session_id': session.id if session else None
                        }

                        return redirect(url_for('research_workflow.research_step',
                                              analysis_id=new_research_session.id,
                                              item_id=all_items[0].id))
                    else:
                        flash('Investment checklist has no items to evaluate', 'warning')
                        return redirect(url_for('research_workflow.project_dashboard', project_id=project_id))

                except Exception:
                    current_app.logger.exception('Error starting research session')
                    db.session.rollback()
                    flash('Error starting research session. Please try again.', 'error')
                    return redirect(url_for('research_workflow.project_dashboard', project_id=project_id))
        else:
            # Nothing resolved: say why, then offer the picker
            override = (project.step_overrides or {}).get(str(step_index)) or {}
            had_binding = override.get('checklist_id') or (step.get('config') or {}).get('checklist_id')
            if had_binding:
                flash('The investment checklist for this step is no longer available. Please select a new checklist to continue.', 'warning')
            else:
                flash('No investment checklist configured for this step. Please select one to continue.', 'info')
            user_checklists = current_user.checklists.all()
            return render_template('select_checklist.html',
                                 title=f"Select Checklist: {step['name']}",
                                 project=project,
                                 step=step,
                                 step_index=step_index,
                                 session=session,
                                 user_checklists=user_checklists)

    elif step['type'] == 'kill_checklist_reference':
        # Handle kill checklist reference
        kill_checklist_id = step['config'].get('kill_checklist_id')
        if kill_checklist_id:
            kill_checklist = KillChecklist.query.get(kill_checklist_id)
            if kill_checklist and kill_checklist.user_id == current_user.id:
                return render_template('execute_kill_checklist_step.html',
                                    title=f"Execute: {step['name']}",
                                    project=project,
                                    step=step,
                                    step_index=step_index,
                                    session=session,
                                    kill_checklist=kill_checklist)
            else:
                flash('Kill checklist not found or access denied', 'error')
                return redirect(url_for('research_workflow.project_dashboard', project_id=project_id))
        else:
            flash('No kill checklist configured for this step', 'warning')
            return redirect(url_for('research_workflow.project_dashboard', project_id=project_id))

    elif step['type'] == 'model':
        model_type = step['config'].get('model_type')
        if model_type == 'SWOT Analysis':
            return redirect(url_for('companies.swot_analysis',
                                  company_id=project.company_id,
                                  project_id=project_id,
                                  step_index=step_index))
    # competitor_analysis falls through to the generic interface below; its
    # template block links to the company's Research > Competitors section.

    elif step['type'] == 'free_research':
        # Free research step - user-defined questions with AI assistance
        session_start_js = format_for_javascript(session.start_time)
        return render_template('free_research_step.html',
                              title=f"Free Research: {step['name']}",
                              project=project,
                              step=step,
                              step_index=step_index,
                              session=session,
                              session_start_js=session_start_js)

    # For other step types, show the generic execution interface
    # Format session start time for JavaScript timer
    session_start_js = format_for_javascript(session.start_time)

    # Get existing notes for this step
    # For thesis_writing steps, use project.investment_thesis
    # For other steps, use project.step_notes[step_index]
    existing_notes = None
    if step['type'] == 'thesis_writing':
        existing_notes = project.investment_thesis or ''
    else:
        if project.step_notes and str(step_index) in project.step_notes:
            existing_notes = project.step_notes[str(step_index)]

    return render_template('execute_step.html',
                          title=f"Execute: {step['name']}",
                          project=project,
                          step=step,
                          step_index=step_index,
                          session=session,
                          session_start_js=session_start_js,
                          existing_notes=existing_notes,
                          findings=_project_findings(project))


@research_workflow_bp.route('/projects/<int:project_id>/complete-step', methods=['POST'])
@login_required
def complete_step(project_id):
    """Mark a step as complete and save notes"""
    project = owned_or_404(ResearchProject, project_id)

    step_index = request.form.get('step_index', type=int)
    notes = request.form.get('notes')
    session_id = request.form.get('session_id', type=int)

    # Complete the work session
    session = None
    if session_id:
        session = WorkSession.query.get(session_id)
        if session and session.user_id == current_user.id:
            finalize_session(session, notes=notes)
            update_project_time(project, step_index, session.duration_minutes)

    complete_project_step(project, step_index, notes=notes)

    # If this is a thesis_writing step, also update project.investment_thesis
    if project.workflow_steps and step_index < len(project.workflow_steps):
        step = project.workflow_steps[step_index]
        if step.get('type') == 'thesis_writing':
            # Store the original BlockNote JSON to preserve formatting
            project.investment_thesis = notes

            # Create ThesisEvolution Version 0 (initial thesis from research)
            existing_v0 = ThesisEvolution.query.filter_by(
                user_id=current_user.id,
                company_id=project.company_id,
                version=0
            ).first()

            if not existing_v0 and project.investment_thesis:
                thesis_evolution = ThesisEvolution(
                    user_id=current_user.id,
                    company_id=project.company_id,
                    version=0,
                    thesis=project.investment_thesis,
                    change_summary='Initial investment thesis from research project',
                    change_trigger=f'Research project: {project.project_name}',
                    conviction_level=project.decision_confidence,
                    is_current=True,
                    created_at=now_utc()
                )
                db.session.add(thesis_evolution)
                logger.info(f"Created ThesisEvolution v0 for company {project.company_id} from research project {project.id}")

    advance_or_complete_project(project, step_index)
    if project.status == 'completed':
        flash('Research project completed! Time to make your investment decision.', 'success')

    try:
        db.session.commit()
        completed_count = current_user.research_projects.filter_by(status='completed').count()
        if completed_count % 5 == 0:  # Every 5 completions
            flash('You have enough data for pattern recognition. Visit the Learning Center to identify patterns.', 'info')

        # Get step info for logging
        step_name = "Unknown Step"
        if project.workflow_steps and step_index < len(project.workflow_steps):
            step_name = project.workflow_steps[step_index].get('name', f'Step {step_index + 1}')

        log_research_activity(
            current_user.id,
            'step_completed',
            project_id=project_id,
            duration_minutes=session.duration_minutes if session_id and session else 0,
            details={'step_name': step_name}
        )

        if project.status == 'completed':
            return redirect(url_for('research_workflow.project_summary', project_id=project_id))
        else:
            flash('Step completed! Moving to next step.', 'success')
            return redirect(url_for('research_workflow.project_dashboard', project_id=project_id))

    except Exception:
        current_app.logger.exception('Error completing step')
        db.session.rollback()
        flash('Error completing step. Please try again.', 'error')
        return redirect(request.referrer)


@research_workflow_bp.route('/projects/<int:project_id>/mark-too-hard', methods=['GET', 'POST'])
@login_required
def mark_too_hard(project_id):
    """Mark a research project as too hard (abandon mid-research)"""
    project = owned_or_404(ResearchProject, project_id)

    if request.method == 'GET':
        # Show the mark as too hard form
        # Get user's sectors for autocomplete
        user_sectors = SectorService.get_user_sectors_list(current_user.id, include_inactive=False)

        return render_template('mark_too_hard.html',
                             title=f"Mark as Too Hard: {project.company.name if project.company else project.project_name}",
                             project=project,
                             user_sectors=user_sectors)

    # POST - Process the form submission
    too_hard_reason = request.form.get('too_hard_reason')
    within_coc = request.form.get('within_circle_of_competence')
    too_hard_notes = request.form.get('too_hard_notes', '').strip()
    sector_action = request.form.get('sector_action')
    sector_id = request.form.get('sector_id', type=int)
    new_sector_name = request.form.get('new_sector_name', '').strip()

    # Validation
    if not too_hard_reason:
        flash('Please select a reason for marking this as too hard', 'error')
        return redirect(request.referrer)

    if not within_coc:
        flash('Please indicate if this is within your circle of competence', 'error')
        return redirect(request.referrer)

    try:
        # Update project - mark as pass (too hard = a type of pass decision)
        project.status = 'completed'
        project.decision = 'pass'
        project.decision_date = now_utc()
        project.too_hard_reason = too_hard_reason
        project.within_circle_of_competence = within_coc
        project.too_hard_notes = too_hard_notes
        project.abandoned_at = now_utc()  # Keep for backwards compatibility / timing

        # Clear pin if this project was pinned
        settings = ResearchSettings.get_or_create(current_user.id)
        if settings.pinned_project_id == project.id:
            settings.pinned_project_id = None

        # Handle sector assignment
        if sector_action == 'existing' and sector_id:
            project.sector_id = sector_id
            # Also update company sector if not set
            if project.company and not project.company.sector_id:
                project.company.sector_id = sector_id

        elif sector_action == 'new' and new_sector_name:
            # Create or find sector
            sector = SectorService.find_or_create_sector(
                current_user.id,
                new_sector_name,
                auto_create=True
            )
            project.sector_id = sector.id
            # Also update company sector if not set
            if project.company and not project.company.sector_id:
                project.company.sector_id = sector.id

        buy_intents.on_research_decision(project, None, {}, now_utc())  # a pass closes any buy plan
        db.session.commit()

        log_research_activity(
            current_user.id,
            'project_passed',
            company_id=project.company_id,
            project_id=project.id,
            details={
                'reason': too_hard_reason,
                'within_coc': within_coc,
                'hours_spent': project.total_hours_spent,
                'pass_type': 'mid_research'
            }
        )

        flash(f'Research project marked as too hard. Time invested: {project.total_hours_spent:.1f} hours', 'info')
        return redirect(url_for('research_workflow.my_projects'))

    except Exception as e:
        db.session.rollback()
        logger.error(f'Error marking project as too hard: {str(e)}')
        flash('Error marking project as too hard. Please try again.', 'error')
        return redirect(request.referrer)


@research_workflow_bp.route('/projects/<int:project_id>/reactivate', methods=['POST'])
@login_required
def reactivate_project(project_id):
    """Reactivate a passed project -- a thin wrapper over ResearchReopenService.

    This used to clear `too_hard_reason`/`too_hard_notes` in place, destroying
    the only record of why the company was passed on. That is the defect issue
    #324 exists to remove, so the route now delegates to the one service that
    snapshots the rejection into `research_reopenings` first. The endpoint
    survives only so bookmarks and any caller still posting here get the safe
    behaviour instead of the destructive one; the project dashboard's own
    control is the Reopen modal.
    """
    project = owned_or_404(ResearchProject, project_id)

    if project.decision != 'pass':
        flash('This project is not in a passed/too-hard state', 'warning')
        return redirect(url_for('research_workflow.project_dashboard', project_id=project.id))

    if project.company_id is not None:
        company_name = project.company.name if project.company else project.project_name
        try:
            ResearchReopenService.reopen(current_user.id, project.company_id,
                                         what_changed=None)
        except ReopenNotAllowed as e:
            flash(str(e), 'warning')
            return redirect(url_for('research_workflow.project_dashboard',
                                    project_id=project.id))
        except Exception as e:
            db.session.rollback()
            logger.error(f'Error reactivating project: {str(e)}')
            flash('Error reactivating project. Please try again.', 'error')
            return redirect(request.referrer or url_for('research_workflow.my_projects'))

        log_research_activity(
            current_user.id,
            'project_reactivated',
            company_id=project.company_id,
            project_id=project.id,
            details={
                'reactivated_from': 'too_hard'
            }
        )
        flash(f'Research on {company_name} has been reactivated', 'success')
        return redirect(url_for('research_workflow.project_dashboard', project_id=project.id))

    # No company: ResearchReopenService is keyed on one. It looks the company
    # up to check ownership, walks the state ladder for it, and writes a
    # snapshot row whose company_id is NOT NULL -- none of which is possible
    # for a company-less project (a subject-only write-up). Rather than 500 on
    # a missing company, such a project keeps the old in-place clear. There is
    # nothing to snapshot against, and no company page to reopen from.
    try:
        project.status = 'active'
        project.decision = None
        project.decision_date = None
        project.too_hard_reason = None
        project.too_hard_notes = None
        project.watch_reason = None
        project.watch_notes = None
        project.abandoned_at = None
        project.last_worked_at = now_utc()

        db.session.commit()

        log_research_activity(
            current_user.id,
            'project_reactivated',
            company_id=project.company_id,
            project_id=project.id,
            details={
                'reactivated_from': 'too_hard'
            }
        )

        company_name = project.company.name if project.company else project.project_name
        flash(f'Research on {company_name} has been reactivated', 'success')
        return redirect(url_for('research_workflow.project_dashboard', project_id=project.id))

    except Exception as e:
        db.session.rollback()
        logger.error(f'Error reactivating project: {str(e)}')
        flash('Error reactivating project. Please try again.', 'error')
        return redirect(request.referrer or url_for('research_workflow.my_projects'))


@research_workflow_bp.route('/projects/<int:project_id>/reopen-step/<int:step_index>', methods=['POST'])
@login_required
def reopen_step(project_id, step_index):
    """Reopen a completed step so the user can redo it"""
    project = owned_or_404(ResearchProject, project_id)

    if project.status != 'active':
        flash('Can only reopen steps on active projects', 'warning')
        return redirect(url_for('research_workflow.project_dashboard', project_id=project.id))

    if step_index not in (project.completed_steps or []):
        flash('This step is not completed', 'warning')
        return redirect(url_for('research_workflow.project_dashboard', project_id=project.id))

    try:
        # Remove from completed_steps
        project.completed_steps = [s for s in project.completed_steps if s != step_index]

        # Reset current_step_index to this step if it's earlier
        if step_index < project.current_step_index:
            project.current_step_index = step_index

        db.session.commit()

        step_name = 'this step'
        if project.workflow_steps and step_index < len(project.workflow_steps):
            step_name = project.workflow_steps[step_index].get('name', f'Step {step_index + 1}')

        flash(f'{step_name} has been reopened', 'success')
        return redirect(url_for('research_workflow.project_dashboard', project_id=project.id))

    except Exception as e:
        db.session.rollback()
        logger.error(f'Error reopening step: {str(e)}')
        flash('Error reopening step. Please try again.', 'error')
        return redirect(url_for('research_workflow.project_dashboard', project_id=project.id))


@research_workflow_bp.route('/projects/<int:project_id>/complete-research-step/<int:step_index>')
@login_required
def complete_research_step(project_id, step_index):
    """Complete a checklist step when returning from research session"""
    project = owned_or_404(ResearchProject, project_id)

    # A stale link must not move a finished project's current step backwards
    if step_index in (project.completed_steps or []):
        flash('This step is already complete.', 'info')
        if project.status == 'completed':
            return redirect(url_for('research_workflow.project_summary', project_id=project_id))
        return redirect(url_for('research_workflow.project_dashboard', project_id=project_id))

    try:
        # Mark step as complete
        if not project.completed_steps:
            project.completed_steps = []

        if step_index not in project.completed_steps:
            project.completed_steps = project.completed_steps + [step_index]

        close_open_step_sessions(project, step_index)

        # Save step notes - collect actual research data
        if not project.step_notes:
            project.step_notes = {}

        # Try to collect actual research session data
        research_session_data = collect_research_session_summary(project, step_index)
        project.step_notes[str(step_index)] = research_session_data
        # Explicitly mark the JSON field as modified for SQLAlchemy
        flag_modified(project, 'step_notes')

        # Move to next step if not at the end
        if step_index + 1 < project.step_count:
            project.current_step_index = step_index + 1
        else:
            project.status = 'completed'
            project.completed_at = now_utc()

        db.session.commit()

        # Clear research context since we're done with this step
        flask_session.pop('research_context', None)

        if project.status == 'completed':
            flash('Research project completed! Review your findings.', 'success')
            return redirect(url_for('research_workflow.project_summary', project_id=project_id))
        else:
            flash('Research step completed! Moving to next step.', 'success')
            return redirect(url_for('research_workflow.project_dashboard', project_id=project_id))

    except Exception:
        current_app.logger.exception('Error completing research step')
        db.session.rollback()
        flash('Error completing research step. Please try again.', 'error')
        return redirect(request.referrer)


@research_workflow_bp.route('/projects/<int:project_id>/skip-step/<int:step_index>', methods=['POST'])
@login_required
@json_errors
def skip_step(project_id, step_index):
    """Skip a non-critical step in the workflow"""
    project = owned_or_404(ResearchProject, project_id)

    step = project.get_step(step_index)
    if not step:
        return json_error('Invalid step')

    # Check if step is required/critical
    if step.get('required', False):
        return json_error('Cannot skip required steps')

    # Mark step as completed with a note that it was skipped
    if step_index not in project.completed_steps:
        project.completed_steps = project.completed_steps + [step_index]

    if not project.step_notes:
        project.step_notes = {}
    project.step_notes[str(step_index)] = "[SKIPPED]"
    flag_modified(project, 'step_notes')

    # Move to next step
    if step_index + 1 < project.step_count:
        project.current_step_index = step_index + 1
    else:
        project.status = 'completed'
        project.completed_at = now_utc()

    project.last_worked_at = now_utc()

    db.session.commit()
    return json_success('Step skipped')


@research_workflow_bp.route('/projects/<int:project_id>/update-step-checklist/<int:step_index>', methods=['POST'])
@login_required
def update_step_checklist(project_id, step_index):
    """Update the checklist for a specific step (with option to update template)"""
    project = owned_or_404(ResearchProject, project_id)

    checklist_id = request.form.get('checklist_id', type=int)
    update_template = request.form.get('update_template') == 'yes'

    if not checklist_id:
        flash('Please select a checklist', 'error')
        return redirect(url_for('research_workflow.execute_step', project_id=project_id, step_index=step_index))

    # Verify checklist exists and belongs to user
    checklist = owned_or_404(Checklist, checklist_id)

    tstep = template_step(project, step_index)
    bound = owned_checklist(current_user.id, tstep['config'].get('checklist_id')) if tstep else None

    if tstep is None or bound is None or bound.id == checklist_id:
        # Project-only choice, or a first choice that fills a blank template
        record_step_override(project, step_index, checklist_id)
        if tstep is not None and bound is None:
            fill_template_blank(project, step_index, checklist_id, current_user.id)
            flash(f'Checklist set for this project and template "{project.template.name}"', 'success')
        else:
            flash('Checklist updated for this project', 'success')
    else:
        # The template is bound to a different checklist: replacing it still asks
        other_active_projects = ResearchProject.query.filter(
            ResearchProject.template_id == project.template_id,
            ResearchProject.id != project_id,
            ResearchProject.status.in_(['active', 'paused'])
        ).count()

        if 'update_template' not in request.form and other_active_projects == 0:
            return render_template('confirm_checklist_update.html',
                                 title="Update Template?",
                                 project=project,
                                 step_index=step_index,
                                 checklist=checklist,
                                 checklist_id=checklist_id)

        record_step_override(project, step_index, checklist_id)
        if update_template and other_active_projects == 0:
            template = project.template
            tstep['config'] = {**tstep['config'], 'checklist_id': checklist_id}
            flag_modified(template, 'workflow_steps')
            flash(f'Checklist updated for this project and template "{template.name}"', 'success')
        else:
            flash('Checklist updated for this project only', 'success')

    try:
        db.session.commit()
        return redirect(url_for('research_workflow.execute_step', project_id=project_id, step_index=step_index))
    except Exception:
        current_app.logger.exception('Error updating checklist')
        db.session.rollback()
        flash('Error updating checklist. Please try again.', 'error')
        return redirect(url_for('research_workflow.project_dashboard', project_id=project_id))


@research_workflow_bp.route('/projects/<int:project_id>/steps/<int:step_index>/return-from-checklist')
@login_required
def return_from_checklist(project_id, step_index):
    """Handle return from legacy checklist execution to research workflow"""
    project = owned_or_404(ResearchProject, project_id)

    # Get the research context from session
    research_context = flask_session.pop('research_context', None)
    if research_context and research_context.get('project_id') == project_id:

        # Mark the step as completed (similar to complete_step route)
        if project.workflow_steps and step_index < len(project.workflow_steps):
            # Mark step as complete
            if not project.completed_steps:
                project.completed_steps = []

            if step_index not in project.completed_steps:
                project.completed_steps = project.completed_steps + [step_index]

            # Save step notes
            if not project.step_notes:
                project.step_notes = {}
            project.step_notes[str(step_index)] = 'Completed via legacy investment checklist'
            flag_modified(project, 'step_notes')
            close_open_step_sessions(project, step_index)

            # Update last worked timestamp
            project.last_worked_at = now_utc()

            try:
                db.session.commit()
                flash('Investment checklist step completed successfully!', 'success')
            except Exception:
                current_app.logger.exception('Error updating project progress')
                db.session.rollback()
                flash('Error updating project progress. Please try again.', 'error')

        # Redirect back to project dashboard
        return redirect(url_for('research_workflow.project_dashboard', project_id=project_id))
    else:
        # No valid research context, just go to project dashboard
        flash('Returned from checklist execution', 'info')
        return redirect(url_for('research_workflow.project_dashboard', project_id=project_id))


MAX_WATCH_TARGET = Decimal(10) ** 20  # Numeric(24,4) column limit


def _read_target_form(ticker):
    """Read target_metric/target_value/target_currency from the form.

    Returns (metric, value, currency, error). Market cap and EV are typed in
    billions and stored in full units. error is a flash message or None.
    """
    metric = request.form.get('target_metric', 'price').strip() or 'price'
    if metric not in WATCH_TARGET_METRICS:
        return None, None, None, 'Enter a target above 0'
    value = parse_target_value(request.form.get('target_value', ''))
    if value is None:
        return None, None, None, 'Enter a target above 0'
    if metric != 'price':
        value = value * Decimal(10) ** 9
    if value >= MAX_WATCH_TARGET:
        return None, None, None, 'Target value is too large'
    currency = request.form.get('target_currency', '').strip().upper()[:3]
    if not currency:
        currency = CurrencyService.detect_currency_from_ticker(ticker)
    return metric, value, currency, None


@research_workflow_bp.route('/projects/<int:project_id>/move-to-watchlist', methods=['POST'])
@login_required
def move_to_watchlist(project_id):
    """Move an active research project to the watchlist with a reason"""
    project = ResearchProject.query.get_or_404(project_id)

    if project.user_id != current_user.id:
        if request.headers.get('Content-Type') == 'application/json':
            return json_error('Access denied', status_code=403)
        flash('Access denied', 'error')
        return redirect(url_for('research_workflow.my_projects'))

    if project.status not in ('active', 'paused'):
        if request.headers.get('Content-Type') == 'application/json':
            return json_error('Only active or paused projects can be moved to the watchlist')
        flash('Only active or paused projects can be moved to the watchlist', 'warning')
        return redirect(url_for('research_workflow.project_dashboard', project_id=project.id))

    try:
        watch_reason = request.form.get('watch_reason', '').strip()
        watch_notes = request.form.get('watch_notes', '').strip()

        if not watch_reason:
            if request.headers.get('Content-Type') == 'application/json':
                return json_error('Watch reason is required')
            flash('Please select a watch reason', 'error')
            return redirect(url_for('research_workflow.project_dashboard', project_id=project.id))

        if watch_reason not in WATCH_REASONS:
            if request.headers.get('Content-Type') == 'application/json':
                return json_error('Invalid watch reason')
            flash('Invalid watch reason', 'error')
            return redirect(url_for('research_workflow.project_dashboard', project_id=project.id))

        target = None
        ticker = project.company.ticker_symbol if project.company else None
        # Without a ticker the nightly check can never test a target, so none is asked for.
        if watch_reason == 'valuation_too_high' and ticker:
            metric, value, currency, error = _read_target_form(ticker)
            if error:
                if request.headers.get('Content-Type') == 'application/json':
                    return json_error(error)
                flash(error, 'error')
                return redirect(url_for('research_workflow.project_dashboard', project_id=project.id))
            target = (metric, value, currency)

        project.decision = 'watchlist'
        project.decision_date = now_utc()
        project.watch_reason = watch_reason
        # Start from a clean slate: a target (and its hit/dismiss state) left over from
        # an earlier stint on the watchlist must not come back.
        clear_target(project)
        if target:
            set_target(project, *target)
        project.watch_notes = watch_notes
        project.last_worked_at = now_utc()
        # Status stays 'active' — research is preserved and can continue

        # Clear pin if this project was pinned
        settings = ResearchSettings.get_or_create(current_user.id)
        if settings.pinned_project_id == project.id:
            settings.pinned_project_id = None

        # Auto-log to company journal
        if project.company_id:
            reason_labels = {
                'valuation_too_high': 'Valuation too high',
                'waiting_for_catalyst': 'Waiting for catalyst',
                'lower_priority': 'Lower priority',
                'other': 'Other',
            }
            content_parts = [f'Moved to watchlist. Reason: {reason_labels.get(watch_reason, watch_reason)}.']
            if watch_notes:
                content_parts.append(f'\n\n{watch_notes}')
            if target:
                metric, value, currency = target
                content_parts.append(
                    f' Target: {WATCH_TARGET_METRIC_LABELS[metric]} ≤ '
                    f'{format_watch_value(metric, value, currency)}.')
            db.session.add(JournalEntry(
                user_id=current_user.id,
                company_id=project.company_id,
                project_id=project.id,
                title='Moved to Watchlist',
                entry_type='investment_action',
                content=''.join(content_parts),
                sentiment='neutral',
                tags=['moved-to-watchlist', 'investment-action'],
                source='research_workflow',
            ))

        try:
            plan = buy_intents.on_research_decision(
                project, None, request.form.to_dict(), now_utc(),
                can_create=user_has_feature(current_user, 'portfolio_intelligence'))
        except IntentError as e:
            db.session.rollback()
            if request.headers.get('Content-Type') == 'application/json':
                return json_error(str(e))
            flash(str(e), 'error')
            return redirect(url_for('research_workflow.project_dashboard', project_id=project.id))

        db.session.commit()

        log_research_activity(
            current_user.id,
            'project_watchlisted',
            company_id=project.company_id,
            project_id=project.id,
            details={
                'watch_reason': watch_reason,
                'progress': project.progress_percentage,
                'hours_spent': project.total_hours_spent,
            }
        )

        company_name = project.company.name if project.company else project.project_name
        flash(f'{company_name} moved to watchlist. You can continue research or revisit later.', 'info')
        if plan is not None:
            flash('Buy plan saved: it waits for your target.', 'info')
        if watch_reason == 'valuation_too_high' and not ticker:
            flash('Add a ticker to set a valuation target', 'info')
        return redirect(url_for('research_workflow.my_projects'))

    except Exception as e:
        db.session.rollback()
        logger.error(f'Error moving project to watchlist: {str(e)}')
        flash('Error moving project to watchlist. Please try again.', 'error')
        return redirect(url_for('research_workflow.project_dashboard', project_id=project.id))


@research_workflow_bp.route('/projects/<int:project_id>/watch-metrics')
@login_required
def watch_metrics(project_id):
    """Current price, market cap and EV for the watchlist target modal."""
    project = ResearchProject.query.get_or_404(project_id)
    if project.user_id != current_user.id:
        return json_error('Access denied', status_code=403)
    ticker = project.company.ticker_symbol if project.company else None
    metrics = FinancialDataService().get_watch_metrics(ticker) if ticker else None
    if not metrics:
        return json_error('Could not fetch current values', status_code=502)
    return json_success(**metrics)


@research_workflow_bp.route('/projects/<int:project_id>/watch-target', methods=['POST'])
@login_required
def set_watch_target(project_id):
    """Set, change or clear the valuation target of a watchlisted project."""
    project = ResearchProject.query.get_or_404(project_id)
    if project.user_id != current_user.id:
        flash('Access denied', 'error')
        return redirect(url_for('research_workflow.my_projects'))
    if project.decision != 'watchlist':
        flash('Only watchlisted projects can have a target', 'warning')
        return redirect(url_for('research_workflow.my_projects'))

    if request.form.get('clear') == '1' and not request.form.get('target_value', '').strip():
        clear_target(project)
        buy_intents.on_watch_target_changed(project, now_utc())
        db.session.commit()
        flash('Target removed', 'info')
        return redirect(url_for('research_workflow.my_projects'))

    ticker = project.company.ticker_symbol if project.company else None
    metric, value, currency, error = _read_target_form(ticker)
    if error:
        flash(error, 'error')
        return redirect(url_for('research_workflow.my_projects'))
    try:
        set_target(project, metric, value, currency)
    except ValueError:
        flash('Enter a target above 0', 'error')
        return redirect(url_for('research_workflow.my_projects'))
    if 'watch_amount' in request.form:  # the modal's "If it gets there, I'll buy" field
        try:
            buy_intents.on_research_decision(
                project, 'watchlist', request.form.to_dict(), now_utc(),
                can_create=user_has_feature(current_user, 'portfolio_intelligence'))
        except IntentError as e:
            db.session.rollback()
            flash(str(e), 'error')
            return redirect(url_for('research_workflow.my_projects'))
    else:
        buy_intents.on_watch_target_changed(project, now_utc())
    db.session.commit()
    flash('Target saved', 'info')
    return redirect(url_for('research_workflow.my_projects'))


@research_workflow_bp.route('/projects/<int:project_id>/watch-target/dismiss', methods=['POST'])
@login_required
def dismiss_watch_target(project_id):
    """Dismiss a reached-target alert until the target is edited."""
    project = ResearchProject.query.get_or_404(project_id)
    if project.user_id != current_user.id:
        flash('Access denied', 'error')
        return redirect(url_for('research_workflow.my_projects'))
    # Only an active hit can be dismissed; a stale or replayed post changes nothing.
    if project.decision == 'watchlist' and project.watch_target_hit_at is not None:
        project.watch_target_dismissed_at = now_utc()
        db.session.commit()
    return redirect(request.referrer or url_for('research_workflow.my_projects'))


@research_workflow_bp.route('/projects/<int:project_id>/remove-from-watchlist', methods=['POST'])
@login_required
def remove_from_watchlist(project_id):
    """Remove an active project from the watchlist (undo mid-research watchlisting)"""
    project = owned_or_404(ResearchProject, project_id)

    if project.status != 'active' or project.decision != 'watchlist':
        flash('This project is not on the watchlist as an active project', 'warning')
        return redirect(url_for('research_workflow.project_dashboard', project_id=project.id))

    try:
        project.decision = None
        project.decision_date = None
        project.watch_reason = None
        project.watch_notes = None
        clear_target(project)
        project.last_worked_at = now_utc()
        buy_intents.on_research_closed(project, 'Removed from the watchlist', now_utc())

        db.session.commit()

        company_name = project.company.name if project.company else project.project_name
        flash(f'{company_name} removed from watchlist. Back to active research.', 'success')
        return redirect(url_for('research_workflow.project_dashboard', project_id=project.id))

    except Exception as e:
        db.session.rollback()
        logger.error(f'Error removing project from watchlist: {str(e)}')
        flash('Error removing project from watchlist. Please try again.', 'error')
        return redirect(url_for('research_workflow.project_dashboard', project_id=project.id))


@research_workflow_bp.route('/projects/<int:project_id>/edit-workflow', methods=['GET', 'POST'])
@login_required
def edit_project_workflow(project_id):
    """Edit the workflow steps for this specific project (snapshot only, not the source template)"""
    from app.research_workflow.template_routes import STEP_TYPES, MENTAL_MODELS

    project = owned_or_404(ResearchProject, project_id)

    if request.method == 'POST':
        # Rebuild workflow steps from form data (same logic as edit_template)
        workflow_steps = build_workflow_steps_from_form(request.form)

        project.workflow_snapshot = workflow_steps
        flag_modified(project, 'workflow_snapshot')

        try:
            db.session.commit()
            flash('Project workflow updated successfully!', 'success')
            return redirect(url_for('research_workflow.project_dashboard', project_id=project.id))
        except Exception:
            current_app.logger.exception('Error updating workflow')
            db.session.rollback()
            flash('Error updating workflow. Please try again.', 'error')

    # Reuse the create_template.html form
    user_checklists = [{'id': cl.id, 'name': cl.name} for cl in current_user.checklists.all()]
    user_kill_checklists = [{'id': kc.id, 'name': kc.name} for kc in current_user.kill_checklists.all()]

    return render_template('create_template.html',
                          title=f"Edit Workflow: {project.project_name}",
                          template=project.template,
                          workflow_steps_override=project.workflow_steps,
                          project=project,
                          user_checklists=user_checklists,
                          user_kill_checklists=user_kill_checklists,
                          step_types=STEP_TYPES,
                          mental_models=MENTAL_MODELS)
