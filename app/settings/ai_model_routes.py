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
AI Model Settings Routes

Allows users to select which AI model to use for each prompt category.
Overrides are stored in the UserAIPreference table and take priority over
YAML defaults and task-based routing.
"""

from flask import Blueprint, render_template, request, jsonify, flash, redirect, url_for
from flask_login import login_required, current_user
import logging

from app import db, limiter
from app.celery_tasks.tasks_knowledge import SOFT_TIME_LIMIT as KNOWLEDGE_RUN_TIME_LIMIT
from app.models import ResearchSettings
from app.models.user_ai_preferences import UserAIPreference
from app.services.ai.config import AIModel, AIProvider, get_ai_config
from app.services.ai.prompt_service import prompt_service
from app.services.ai_check import AICheckError
from app.services.exit_watch import ExitWatchError
from app.services.exit_watch.check import PROMPT_CATEGORY as EXIT_CATEGORY, SEARCH_CAPABLE, require_search_capable
from app.services.ai_check.pricing import provider_of
from app.services.argos.knowledge_index import index_status
from app.services.background_tasks import BackgroundTaskService
from app.services.ai_check.setup import (
    MAX_SEARCH_BUDGET, MIN_SEARCH_BUDGET, PREF_PREFIX, STAGES, STAGE_TITLES, check_stage_model, model_label,
    canonical, my_setup_choice, stage_default, stage_options, user_search_budget,
)

logger = logging.getLogger(__name__)

# Re-index now: once per user per 10 minutes. A run still pending or running past
# twice the task's time limit is dead and shown as failed.
REINDEX_RATE_LIMIT = '1 per 10 minutes'
KNOWLEDGE_RUN_STALL_SECONDS = KNOWLEDGE_RUN_TIME_LIMIT * 2

ai_model_bp = Blueprint(
    'ai_models', __name__,
    url_prefix='/settings/ai-models',
    template_folder='templates',
)

# Display-friendly names for prompt categories
CATEGORY_LABELS = {
    'screening': 'Kill Checklist Screening',
    'research': 'Research Analysis',
    'research_journal': 'Research Journal',
    'companion': 'Research Companion',
    'checkpoint': 'Checkpoint Analysis',
    'intelligence': 'AI Intelligence',
    'portfolio': 'Portfolio Analytics',
    'kill_checklist': 'Kill Criterion Suggestions',
    'exit_criteria': 'Exit criteria',
}

CATEGORY_ICONS = {
    'screening': 'bi-funnel',
    'research': 'bi-search',
    'research_journal': 'bi-journal-text',
    'companion': 'bi-chat-dots',
    'checkpoint': 'bi-flag',
    'intelligence': 'bi-lightbulb',
    'portfolio': 'bi-pie-chart',
    'kill_checklist': 'bi-lightbulb',
    'exit_criteria': 'bi-door-open',
}


def _get_available_models():
    """Build the list of models available for selection, grouped by provider."""
    config = get_ai_config()
    models = []

    # Gemini models
    if config.is_provider_available(AIProvider.GEMINI):
        models.extend([
            {'id': 'gemini-4-carbon', 'name': 'Gemini 4 Carbon', 'provider': 'gemini'},
            {'id': 'gemini-3.8-flash', 'name': 'Gemini 3.8 Flash', 'provider': 'gemini'},
            {'id': 'gemini-3.6-flash', 'name': 'Gemini 3.6 Flash', 'provider': 'gemini'},
            {'id': 'gemini-3.5-flash-lite', 'name': 'Gemini 3.5 Flash Lite', 'provider': 'gemini'},
            {'id': 'gemini-3-flash-preview', 'name': 'Gemini 3 Flash (Legacy)', 'provider': 'gemini'},
            {'id': 'gemini-3.1-pro-preview', 'name': 'Gemini 3.1 Pro (Preview)', 'provider': 'gemini'},
            {'id': 'gemini-2.5-flash', 'name': 'Gemini 2.5 Flash', 'provider': 'gemini'},
            {'id': 'gemini-2.5-pro', 'name': 'Gemini 2.5 Pro', 'provider': 'gemini'},
        ])

    # Claude models
    if config.is_provider_available(AIProvider.CLAUDE):
        models.extend([
            {'id': 'claude-sonnet-5', 'name': 'Claude Sonnet 5', 'provider': 'claude'},
            {'id': 'claude-opus-5', 'name': 'Claude Opus 5', 'provider': 'claude'},
        ])

    # DeepSeek models
    if config.is_provider_available(AIProvider.DEEPSEEK):
        models.extend([
            {'id': 'deepseek-flash', 'name': 'DeepSeek V4 Flash', 'provider': 'deepseek'},
            {'id': 'deepseek-v4-pro', 'name': 'DeepSeek V4 Pro', 'provider': 'deepseek'},
        ])

    return models


def _ai_check_choice(user_id, stage):
    """The user's saved model for a stage, or None. A retired id shows as its replacement."""
    saved = my_setup_choice(user_id, stage)
    return canonical(saved) if saved else None


def _ai_check_rows(user_id):
    return [{
        'stage': stage, 'title': STAGE_TITLES[stage], 'category': PREF_PREFIX + stage,
        'options': stage_options(stage), 'current': _ai_check_choice(user_id, stage),
        'default_label': model_label(stage_default(stage)),
    } for stage in STAGES]


def _check_ai_check_choice(category, model_id):
    """For ai_check:<stage> categories: the canonical model id, or raise AICheckError."""
    stage = category[len(PREF_PREFIX):]
    if stage not in STAGES:
        raise AICheckError('Unknown AI check stage.')
    return check_stage_model(stage, model_id)


def _models_for(category, available_models):
    """The models a category's dropdown offers: Exit criteria needs web search."""
    if category == EXIT_CATEGORY:
        return [m for m in available_models if canonical(m['id']) in SEARCH_CAPABLE]
    return available_models


def _get_categories_with_defaults():
    """Get all prompt categories with their YAML default model/provider."""
    categories = []
    all_prompts = prompt_service.list_all_prompts()

    for category in sorted(all_prompts):
        prompt_names = prompt_service.list_templates(category)
        if not prompt_names or prompt_service.is_internal_category(category):
            continue
        # Use the first prompt in the category to get default model info
        try:
            info = prompt_service.get_prompt_info(category, prompt_names[0])
        except (ValueError, IndexError):
            continue

        categories.append({
            'name': category,
            'label': CATEGORY_LABELS.get(category, category.replace('_', ' ').title()),
            'icon': CATEGORY_ICONS.get(category, 'bi-gear'),
            'default_model': info.get('model'),
            'default_provider': info.get('preferred_provider'),
            'prompt_count': len(prompt_names),
        })

    return categories


def _visible_preferences(user_id):
    """The user's overrides, minus orphaned ones for internal-only categories."""
    return {name: pref for name, pref in UserAIPreference.get_user_preferences(user_id).items()
            if not prompt_service.is_internal_category(name)}


@ai_model_bp.route('/')
@login_required
def ai_model_settings():
    """Main AI model settings page."""
    categories = _get_categories_with_defaults()
    available_models = _get_available_models()
    user_prefs = _visible_preferences(current_user.id)

    # Merge user overrides into category data
    for cat in categories:
        cat['models'] = _models_for(cat['name'], available_models)
        pref = user_prefs.get(cat['name'])
        if pref:
            cat['user_model'] = canonical(pref.model_override)  # a retired id shows as its replacement
            cat['user_provider'] = pref.provider_override
        else:
            cat['user_model'] = None
            cat['user_provider'] = None

    override_count = sum(1 for c in categories if c['user_model'])

    return render_template(
        'ai_model_settings.html',
        active_section='ai',
        categories=categories,
        available_models=available_models,
        override_count=override_count,
        ai_check_rows=_ai_check_rows(current_user.id),
        ai_check_search_budget=user_search_budget(current_user.id),
        search_budget_range=(MIN_SEARCH_BUDGET, MAX_SEARCH_BUDGET),
        knowledge=index_status(current_user),
    )


@ai_model_bp.route('/set', methods=['POST'])
@login_required
def set_model_preference():
    """Set a model override for a prompt category."""
    category = request.form.get('category')
    model_id = request.form.get('model_id')

    if not category:
        flash('Invalid category', 'error')
        return redirect(url_for('ai_models.ai_model_settings'))

    if prompt_service.is_internal_category(category):
        flash('Unknown category', 'error')
        return redirect(url_for('ai_models.ai_model_settings'))

    if not model_id or model_id == 'default':
        # Clear the override
        UserAIPreference.clear_preference(current_user.id, category)
        db.session.commit()
        flash(f'Reset {CATEGORY_LABELS.get(category, category)} to default', 'success')
        return redirect(url_for('ai_models.ai_model_settings'))

    if category.startswith(PREF_PREFIX):
        try:
            model_id = _check_ai_check_choice(category, model_id)
        except AICheckError as exc:
            flash(str(exc), 'error')
            return redirect(url_for('ai_models.ai_model_settings'))
        UserAIPreference.set_preference(user_id=current_user.id, prompt_category=category,
                                        model_override=model_id, provider_override=provider_of(model_id))
        db.session.commit()
        flash(f'AI check {category[len(PREF_PREFIX):]} set to {model_label(model_id)}', 'success')
        return redirect(url_for('ai_models.ai_model_settings'))

    if category == EXIT_CATEGORY:
        try:
            model_id = require_search_capable(model_id)
        except ExitWatchError as exc:
            flash(str(exc), 'error')
            return redirect(url_for('ai_models.ai_model_settings'))

    # Resolve model to get provider
    try:
        model_enum = AIModel.from_string(model_id)
        provider_str = model_enum.provider.value
    except (ValueError, KeyError):
        flash(f'Unknown model: {model_id}', 'error')
        return redirect(url_for('ai_models.ai_model_settings'))

    UserAIPreference.set_preference(
        user_id=current_user.id,
        prompt_category=category,
        model_override=model_id,
        provider_override=provider_str,
    )
    db.session.commit()

    model_name = model_id
    for m in _get_available_models():
        if m['id'] == model_id:
            model_name = m['name']
            break

    flash(f'{CATEGORY_LABELS.get(category, category)} set to {model_name}', 'success')
    return redirect(url_for('ai_models.ai_model_settings'))


@ai_model_bp.route('/ai-check-search-budget', methods=['POST'])
@login_required
def set_ai_check_search_budget():
    """Web searches allowed per AI check run (1–10); frozen on each run when it starts."""
    try:
        budget = int(request.form.get('search_budget', ''))
    except ValueError:
        budget = None
    if budget is None or not MIN_SEARCH_BUDGET <= budget <= MAX_SEARCH_BUDGET:
        flash(f'Web searches per run must be a whole number from {MIN_SEARCH_BUDGET} to {MAX_SEARCH_BUDGET}.', 'error')
        return redirect(url_for('ai_models.ai_model_settings'))
    settings = ResearchSettings.get_or_create(current_user.id)
    settings.ai_check_search_budget = budget
    db.session.commit()
    flash(f'AI check web searches per run set to {budget}', 'success')
    return redirect(url_for('ai_models.ai_model_settings'))


@ai_model_bp.route('/knowledge-context', methods=['POST'])
@login_required
def set_knowledge_context():
    """Opt in or out of AI-written context for the companion knowledge index. Applied on the next run."""
    current_user.knowledge_context_enabled = request.form.get('enabled') == 'on'
    db.session.commit()
    if current_user.knowledge_context_enabled:
        flash('AI will add context to your notes from the next index run', 'success')
    else:
        flash('Your notes will be indexed with a plain label from the next run, without AI context', 'success')
    return redirect(url_for('ai_models.ai_model_settings', _anchor='companion-knowledge'))


def _current_user_key():
    return f'user:{current_user.id}'


@ai_model_bp.route('/knowledge/reindex', methods=['POST'])
@login_required
@limiter.limit(REINDEX_RATE_LIMIT, key_func=_current_user_key)
def reindex_knowledge():
    """Re-index now: queue the current user's knowledge index run (or return the one in flight)."""
    if not current_user.ai_consent_given:
        return jsonify({'error': 'Companion search needs AI features. Turn them on first.'}), 403
    return jsonify({'task_id': BackgroundTaskService.start_knowledge_reindex(current_user.id)})


@ai_model_bp.route('/knowledge/status')
@login_required
def knowledge_status():
    """The current user's knowledge index status, polled while a run is in progress."""
    status = index_status(current_user)
    last_run = status['last_run']
    if last_run and last_run['status'] in ('pending', 'running'):
        BackgroundTaskService.fail_if_stalled(last_run['id'], current_user.id, KNOWLEDGE_RUN_STALL_SECONDS)
        status = index_status(current_user)
    return jsonify(status)


@ai_model_bp.route('/reset-all', methods=['POST'])
@login_required
def reset_all_model_preferences():
    """Reset all model overrides to defaults."""
    prefs = UserAIPreference.query.filter_by(user_id=current_user.id).all()
    for pref in prefs:
        db.session.delete(pref)
    db.session.commit()
    flash('All AI model preferences reset to defaults', 'success')
    return redirect(url_for('ai_models.ai_model_settings'))


# ============================================
# API ENDPOINTS (for AJAX)
# ============================================

@ai_model_bp.route('/api/preferences')
@login_required
def api_get_preferences():
    """Get user's current AI model preferences."""
    prefs = _visible_preferences(current_user.id)
    return jsonify({
        'preferences': {k: v.to_dict() for k, v in prefs.items()}
    })


@ai_model_bp.route('/api/set', methods=['POST'])
@login_required
def api_set_preference():
    """API endpoint to set a model preference."""
    data = request.get_json(silent=True) or {}
    category = data.get('category')
    model_id = data.get('model_id')

    if not category:
        return jsonify({'success': False, 'error': 'Missing category'}), 400

    if prompt_service.is_internal_category(category):
        return jsonify({'success': False, 'error': 'Unknown category'}), 400

    if not model_id or model_id == 'default':
        UserAIPreference.clear_preference(current_user.id, category)
        db.session.commit()
        return jsonify({'success': True, 'message': 'Reset to default'})

    if category.startswith(PREF_PREFIX):
        try:
            model_id = _check_ai_check_choice(category, model_id)
        except AICheckError as exc:
            return jsonify({'success': False, 'error': str(exc)}), 400
        UserAIPreference.set_preference(user_id=current_user.id, prompt_category=category,
                                        model_override=model_id, provider_override=provider_of(model_id))
        db.session.commit()
        return jsonify({'success': True, 'category': category, 'model_id': model_id})

    if category == EXIT_CATEGORY:
        try:
            model_id = require_search_capable(model_id)
        except ExitWatchError as exc:
            return jsonify({'success': False, 'error': str(exc)}), 400

    try:
        model_enum = AIModel.from_string(model_id)
        provider_str = model_enum.provider.value
    except (ValueError, KeyError):
        return jsonify({'success': False, 'error': f'Unknown model: {model_id}'}), 400

    UserAIPreference.set_preference(
        user_id=current_user.id,
        prompt_category=category,
        model_override=model_id,
        provider_override=provider_str,
    )
    db.session.commit()
    return jsonify({'success': True, 'category': category, 'model_id': model_id})


@ai_model_bp.route('/api/available-models')
@login_required
def api_available_models():
    """Get list of available models."""
    return jsonify({'models': _get_available_models()})
