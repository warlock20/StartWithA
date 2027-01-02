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
Companion tools + the ownership-bound ToolExecutor.

`COMPANION_TOOLS` are the schemas the model sees (names, descriptions, JSON-Schema
params). `ToolExecutor` is the SECURITY BOUNDARY: it binds `current_user.id` at
construction and validates ownership of every company/project/resource id before
touching a service. The model never supplies a user id and cannot reach another
user's data — a bad id returns an error string, never a leak.

Each tool is a thin wrapper over a service we already have; results are returned
as compact JSON (dates/Decimals stringified) for the model to read.
"""

import json
import decimal
import hashlib
import logging
import dataclasses

from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import case, func, or_

from app import db
from app.services.ai.tool_calling import ToolSpec, ToolResult
from app.services.argos.agenda import build_agenda
from app.services.argos.core import ArgosService
from app.services.argos.data_query import (
    AGGREGATE_OPS, FILTER_OPS, MAX_LIMIT, QueryError, describe_query, run_query)
from app.services.argos.knowledge_search import search_my_knowledge, search_unavailable_reason, get_resource
from app.services.portfolio_intelligence import PortfolioIntelligenceService
from app.models.company import Company
from app.models.portfolio import PortfolioPosition
from app.models.user import User
from app.models.research import ChecklistAnalysis, ChecklistAnswer, ResearchProject
from app.utils.checklist_utils import get_all_ordered_items_for_checklist
from app.models.journal import PatternRecognition
from app.models.idea_pipeline import MistakeLog

logger = logging.getLogger(__name__)

# find_company returns at most this many matches; a short query like "a" would
# otherwise list most of the account.
FIND_COMPANY_LIMIT = 10

_STRING = {'type': 'string'}
_STRINGS = {'type': 'array', 'items': _STRING}


COMPANION_TOOLS = [
    ToolSpec(
        'get_portfolio_overview',
        "The user's portfolio: positions, weights, concentration, and how each "
        "holding's actual return compares to its original thesis.",
        {'type': 'object', 'properties': {}},
    ),
    ToolSpec(
        'get_agenda',
        "What is due, stalled, or unanswered across the user's account: destination "
        "checkpoints overdue or due within `horizon_days` (omit for the default), active "
        "research projects that have gone idle, checklist runs and kill-checklist sessions with "
        "unanswered questions, and held positions behind their original thesis. Use "
        "for 'what's due / overdue / pending / stalled / needs attention' questions — "
        "search_my_knowledge cannot answer those.",
        {'type': 'object',
         'properties': {'horizon_days': {'type': 'integer'}}},
    ),
    ToolSpec(
        'get_company_context',
        "Everything the user knows about one company: research state, flags, thesis, "
        "past decision, held position, and their journal/mistake/pattern history for it.",
        {'type': 'object',
         'properties': {'company_id': {'type': 'integer'}},
         'required': ['company_id']},
    ),
    ToolSpec(
        'get_research_project',
        "Findings, questions, flags, and thesis for one research project.",
        {'type': 'object',
         'properties': {'project_id': {'type': 'integer'}},
         'required': ['project_id']},
    ),
    ToolSpec(
        'get_checklist_progress',
        "The state of one checklist run: which company and checklist it is, how far "
        "through it is, and — given `item_id` — the exact question the user is on "
        "plus their answer so far. Use for the checklist run page. `analysis_id` and "
        "`item_id` are given in CURRENT PAGE; never take them from a URL.",
        {'type': 'object',
         'properties': {'analysis_id': {'type': 'integer'},
                        'item_id': {'type': 'integer'}},
         'required': ['analysis_id']},
    ),
    ToolSpec(
        'search_my_knowledge',
        "Semantic search across the user's own research findings, journal notes, "
        "saved links, decisions, and logged mistakes. Use for 'what did I find/note "
        "about X' questions. Optionally scope to one company.",
        {'type': 'object',
         'properties': {'query': {'type': 'string'},
                        'company_id': {'type': 'integer'}},
         'required': ['query']},
    ),
    ToolSpec(
        'get_resource',
        "Fetch the raw text of one note or saved resource returned by "
        "search_my_knowledge (source_type is 'journal' or 'resource').",
        {'type': 'object',
         'properties': {'source_type': {'type': 'string'},
                        'source_id': {'type': 'integer'}},
         'required': ['source_type', 'source_id']},
    ),
    ToolSpec(
        'get_mistakes_and_patterns',
        "The user's past mistakes and behavioural patterns, as facts to weigh against "
        "the current decision.",
        {'type': 'object',
         'properties': {'topic': {'type': 'string'}}},
    ),
    ToolSpec(
        'find_company',
        "Look up any company the user has by name or ticker, including ones that "
        "are not in the ACCOUNT MAP. Returns each match's company_id and how the "
        "user relates to it: 'held', 'researched' (with research_status and "
        "decision, e.g. passed or killed), 'watchlist', or 'other'. Use it to get "
        "the company_id for get_company_context or search_my_knowledge.",
        {'type': 'object',
         'properties': {'query': {'type': 'string'}},
         'required': ['query']},
    ),
    ToolSpec(
        'query_my_data',
        "Count, group, sum or average the user's own records described in the DATA "
        "CATALOG. Use it for how many / how often / how long / on average / which "
        "most often questions. `entity` is a catalog entity. A field path is a "
        "catalog field, `id`, or a field reached through the entity's links, e.g. "
        "`item.text` or `company.research_project.decision_confidence` (at most 3 "
        "links). With `group_by` and/or `aggregates` it returns one row per group "
        "(`group_by` alone counts); otherwise it returns records with `fields` "
        "(default: all of them). Aggregates: count (field optional), sum, avg, "
        "median, min, max. Filters are AND-ed: eq, ne, lt, lte, gt, gte take `value` "
        "or `other_field` (compare two fields, e.g. a buy's date with "
        "company.research_project.completed_at); in takes `values`; is_null and "
        "not_null take nothing; contains matches free text. Values are strings: "
        "'true', '8', '2026-01-31'; a field with listed values only takes those. "
        "An empty field never matches eq/ne/lt/...; use is_null. `order_by` names a "
        "result column, e.g. 'count' or 'avg(research_days)'. Derived fields are "
        f"computed for you. At most {MAX_LIMIT} rows; `truncated` says more exist. "
        "An error says what is allowed: fix the query and call again.",
        {'type': 'object',
         'properties': {
             'entity': _STRING,
             'fields': _STRINGS,
             'group_by': _STRINGS,
             'aggregates': {'type': 'array', 'items': {
                 'type': 'object',
                 'properties': {'op': {'type': 'string', 'enum': list(AGGREGATE_OPS)},
                                'field': _STRING},
                 'required': ['op']}},
             'filters': {'type': 'array', 'items': {
                 'type': 'object',
                 'properties': {'field': _STRING,
                                'op': {'type': 'string', 'enum': list(FILTER_OPS)},
                                'value': _STRING,
                                'values': _STRINGS,
                                'other_field': _STRING},
                 'required': ['field', 'op']}},
             'order_by': {'type': 'array', 'items': {
                 'type': 'object',
                 'properties': {'by': _STRING,
                                'dir': {'type': 'string', 'enum': ['asc', 'desc']}},
                 'required': ['by']}},
             'limit': {'type': 'integer'},
         },
         'required': ['entity']},
    ),
]


class ToolExecutor:
    """Dispatches a ToolCall to its handler, scoped to one user."""

    def __init__(self, user_id):
        self.user_id = user_id
        # Every source actually read while answering, in the order first read.
        # This is a record, not a claim: whatever the model does or doesn't cite,
        # these are the things it was shown. One executor per question.
        self.sources = []
        self._source_numbers = {}

    def _cite(self, source_type, source_id, label):
        """Register a source and return its citation number.

        Re-reading the same source keeps its original number — the user should see
        one card per thing, not one per lookup.
        """
        key = (source_type, source_id)
        if key not in self._source_numbers:
            number = len(self.sources) + 1
            self._source_numbers[key] = number
            self.sources.append({
                'n': number,
                'source_type': source_type,
                'source_id': source_id,
                'label': label or source_type,
            })
        return self._source_numbers[key]

    def __call__(self, call):
        handler = getattr(self, f'_{call.name}', None)
        if handler is None:
            return ToolResult(call.id, f"Unknown tool: {call.name}")
        try:
            data = handler(call.arguments or {})
            return ToolResult(call.id, json.dumps(data, default=str))
        except SoftTimeLimitExceeded:  # the whole answer is out of time, not just this tool
            raise
        except Exception as e:
            logger.warning(f"companion tool {call.name} failed: {e}")
            return ToolResult(call.id, json.dumps({'error': f'Tool failed: {e}'}))

    # --- handlers (each ownership-scoped to self.user_id) ----------------

    def _get_agenda(self, args):
        agenda = build_agenda(self.user_id, args.get('horizon_days'))
        for section in agenda.values():
            if not isinstance(section, dict):
                continue
            for item in section['items']:
                item['citation'] = self._cite(*item.pop('cite'))
        return agenda

    def _get_company_context(self, args):
        company = Company.query.filter_by(
            id=args.get('company_id'), user_id=self.user_id).first()
        if not company:
            return {'error': 'Company not found or access denied'}
        data = ArgosService(self.user_id).build_company_context(company.id).to_summary()
        data['citation'] = self._cite('company', company.id, company.name)
        return data

    def _get_research_project(self, args):
        project = ResearchProject.query.filter_by(
            id=args.get('project_id'), user_id=self.user_id).first()
        if not project:
            return {'error': 'Project not found or access denied'}
        data = ArgosService(self.user_id).build_research_context(project.id).to_dict()
        label = project.project_name or (
            project.company.name if project.company else 'Research project')
        data['citation'] = self._cite('project', project.id, label)
        return data

    def _get_checklist_progress(self, args):
        analysis = ChecklistAnalysis.query.filter_by(
            id=args.get('analysis_id'), user_id=self.user_id).first()
        if not analysis:
            return {'error': 'Checklist run not found or access denied'}

        # Same ordering the page numbers items by, so "question 9" means the same
        # thing to the model as it does on screen.
        items = get_all_ordered_items_for_checklist(analysis.checklist_id)
        answers = ChecklistAnswer.by_item(analysis.id)
        numbers = {item.id: n for n, item in enumerate(items, start=1)}

        def answered(item):
            answer = answers.get(item.id)
            return bool(answer and (answer.answer_text or '').strip())

        company = analysis.company
        checklist = analysis.checklist
        data = {
            'analysis_id': analysis.id,
            'company': company.name if company else None,
            'ticker': company.ticker_symbol if company else None,
            'company_id': analysis.company_id,
            'checklist_name': checklist.name if checklist else None,
            'status': analysis.status,
            'total_items': len(items),
            'answered_items': sum(1 for item in items if answered(item)),
            'current_item': None,
            'items': [{'number': numbers[item.id], 'item_id': item.id,
                       'question': item.text, 'answered': answered(item)}
                      for item in items],
        }

        # An item_id from a different checklist is a wrong question, not another
        # one — report the run without it rather than answering about the wrong
        # question. Mirrors the page's own check.
        item_id = args.get('item_id')
        if item_id:
            item = next((i for i in items if i.id == item_id), None)
            if item is None:
                data['item_error'] = (
                    f'Item {item_id} does not belong to this checklist run.')
            else:
                answer = answers.get(item.id)
                data['current_item'] = {
                    'item_id': item.id,
                    'number': numbers[item.id],
                    'question': item.text,
                    'description': item.description,
                    'answer': answer.answer_text if answer else None,
                    'satisfaction_status': (
                        answer.satisfaction_status if answer else None),
                }

        label = company.name if company else 'Checklist run'
        if checklist:
            label = f'{label} — {checklist.name}'
        data['citation'] = self._cite('checklist', analysis.id, label)
        return data

    def _get_portfolio_overview(self, args):
        service = PortfolioIntelligenceService(self.user_id)
        reality = service.get_thesis_reality_check()
        return {
            'citation': self._cite('portfolio', 0, 'Your portfolio'),
            'positions': [
                dataclasses.asdict(t) if dataclasses.is_dataclass(t) else dict(t.__dict__)
                for t in reality[:20]
            ],
        }

    def _search_my_knowledge(self, args):
        # An explicit reason, so the agent doesn't tell the user they have no notes.
        reason = search_unavailable_reason(self.user_id)
        if reason:
            return {'results': [], 'unavailable': reason}
        results = search_my_knowledge(
            self.user_id, args['query'], args.get('company_id'))
        for result in results:
            result['citation'] = self._cite(
                result['source_type'], result['source_id'], result['title'])
        return {'results': results}

    def _get_resource(self, args):
        resource = get_resource(self.user_id, args['source_type'], args['source_id'])
        if not resource:
            return {'error': 'Not found or access denied'}
        resource['citation'] = self._cite(
            args['source_type'], args['source_id'], resource.get('title'))
        return resource

    def _get_mistakes_and_patterns(self, args):
        # User-wide mistakes + behavioural patterns (not company-scoped).
        mistakes = (MistakeLog.query
                    .filter_by(user_id=self.user_id)
                    .order_by(MistakeLog.id.desc()).limit(8).all())
        patterns = (PatternRecognition.query
                    .filter_by(user_id=self.user_id)
                    .order_by(PatternRecognition.impact_score.desc()).limit(5).all())
        return {
            'mistakes': [
                {'title': m.title, 'type': m.mistake_type, 'lesson': m.lesson_learned,
                 'citation': self._cite('mistake', m.id, m.title)}
                for m in mistakes
            ],
            'patterns': [
                {'name': p.pattern_name, 'impact': p.impact_score,
                 'how_to_avoid': p.how_to_avoid,
                 'citation': self._cite('pattern', p.id, p.pattern_name)}
                for p in patterns
            ],
        }

    def _find_company(self, args):
        query = (args.get('query') or '').strip()
        if not query:
            return {'error': 'query is required'}

        # autoescape: a query of "%" or "_" is a literal, not a wildcard.
        matches = (
            Company.query
            .filter(Company.user_id == self.user_id,
                    or_(Company.name.icontains(query, autoescape=True),
                        Company.ticker_symbol.icontains(query, autoescape=True)))
            .order_by(case((func.lower(Company.ticker_symbol) == query.lower(), 0),
                           else_=1),
                      Company.name, Company.id)
            .limit(FIND_COMPANY_LIMIT + 1)
            .all()
        )
        truncated = len(matches) > FIND_COMPANY_LIMIT
        matches = matches[:FIND_COMPANY_LIMIT]
        ids = [c.id for c in matches]
        if not ids:
            return {'companies': [], 'truncated': False}

        # "held" and "watchlist" mean what they mean in the account map.
        held = {company_id for (company_id,) in (
            db.session.query(PortfolioPosition.company_id)
            .filter(PortfolioPosition.user_id == self.user_id,
                    PortfolioPosition.is_active.is_(True),
                    PortfolioPosition.company_id.in_(ids)))}
        projects = {p.company_id: p for p in ResearchProject.query.filter(
            ResearchProject.user_id == self.user_id,
            ResearchProject.company_id.in_(ids))}
        user = db.session.get(User, self.user_id)
        watched = set()
        if user is not None:
            watched = {c.id for c in user.favorites.filter(Company.id.in_(ids))}

        companies = []
        for company in matches:
            project = projects.get(company.id)
            if company.id in held:
                relation = 'held'
            elif project is not None:
                relation = 'researched'
            elif company.id in watched:
                relation = 'watchlist'
            else:
                relation = 'other'
            entry = {'company_id': company.id, 'name': company.name,
                     'ticker': company.ticker_symbol, 'relation': relation}
            if project is not None:
                entry['research_status'] = project.status
                entry['decision'] = project.decision
            companies.append(entry)
        return {'companies': companies, 'truncated': truncated}

    def _query_my_data(self, args):
        try:
            data = run_query(self.user_id, args)
        except QueryError as e:
            # Worded for the model, which is meant to correct the query and retry.
            return {'error': str(e)}
        # Sums and averages come back as Decimals; give the model numbers, not
        # the quoted strings json's default=str would make of them.
        data['rows'] = [{column: float(value) if isinstance(value, decimal.Decimal) else value
                         for column, value in row.items()} for row in data['rows']]
        # The same query, however its keys are ordered, is one source.
        key = hashlib.sha1(json.dumps(args, sort_keys=True, default=str).encode()).hexdigest()[:12]
        data['citation'] = self._cite('query', key, describe_query(args))
        return data
