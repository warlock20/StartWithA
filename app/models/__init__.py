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

# app/models/__init__.py
# This module imports and exposes all models for backward compatibility

from app import db, login_manager

# Import association tables FIRST (they're referenced by models)
from .associations import (
    favorite_companies,
    competitors_association,
    sector_note_companies,
    sector_snippet_companies,
)

# Import models in dependency order
from .user import User
from .company import (
    Company,
    CompanyResource,
    QualitativeAnalysis,
    FinancialData,
)
from .document_annotation import DocumentAnnotation
from .checklist import (
    Checklist,
    ChecklistItem,
    QuestionBankItem,
    DestinationCheckpoint,
    DocumentImport,
)
from .idea_pipeline import (
    IdeaPipeline,
    KillChecklist,
    KillCriterion,
    KillSession,
    KillAnswer,
    KillChecklistSuggestion,
    IdeaSourceAnalysis,
    MistakeLog,
)
from .research import (
    ChecklistAnalysis,
    ChecklistAnswer,
    ResearchTemplate,
    ResearchProject,
    WorkSession,
    ResearchMetrics,
    ResearchLog,
    FreeResearchQuestion,
    ResearchSettings,
)
from .research_reopening import ResearchReopening
from .ai_check import AICheckRun, AICheckSource, AICheckEvidence
from .sector import (
    Sector,
    SectorAnalysis,
    SectorResearchSection,
    SectorResearchSource,
    SectorResearchSnippet,
    SectorSection,
    SectorNote,
)
from .journal import (
    DecisionJournal,
    JournalEntry,
    JournalAttachment,
    ThesisEvolution,
    LearningNote,
    JournalTemplate,
    InvestmentPostMortem,
    PatternRecognition,
)
from .entry_label import EntryLabel
from .expected_cagr_review import ExpectedCagrReview
from .portfolio import (
    ExchangeRate,
    CorporateAction,
    Transaction,
    PortfolioPosition,
    calculate_fifo_cost_basis,
    update_portfolio_position,
)
from .background_task import BackgroundTask
from .scheduled_job_run import ScheduledJobRun
from .user_monitor_setting import UserMonitorSetting
from .exit_rule_trigger import ExitRuleTrigger
from .trade_intent import TradeIntent
from .sell_intent import SellIntent
from .buy_intent import BuyIntent, BuyZoneEpisode, IntentTranche, IntentTrancheChange
from .research_effectiveness import ResearchEffectivenessDismissal
from .ai_intelligence import (
    ResearchOutcome,
    AIInsight,
    EmbeddingStore,
)
from .configuration import (
    SystemConfig,
    InvestorProfile,
    UserInvestmentProfile,
)
from .prompt_management import (
    PromptUsageLog,
)
from .ai_research_feedback import (
    AIResearchFeedback,
)
from .bias_check import (
    BiasCheckResult,
)
from .portfolio_insight import (
    PortfolioUIInsight,
)
from .market_sweep import (
    MarketSweep,
    MarketSweepCompany,
    MarketSweepDecision,
    CompanySweepLink,
)
from .user_ai_preferences import (
    UserAIPreference,
)
from .knowledge_chunk import (
    KnowledgeChunk,
)



# User loader function required by Flask-Login
# This function is called to reload the user object from the user ID stored in the session
@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))


# Export all models for backward compatibility
__all__ = [
    'ExpectedCagrReview',
    # Database instance
    'db',
    # Association tables
    'favorite_companies',
    'competitors_association',
    'sector_note_companies',
    'sector_snippet_companies',
    # User
    'User',
    # Company models
    'Company',
    'CompanyResource',
    'DocumentAnnotation',
    'QualitativeAnalysis',
    'FinancialData',
    # Checklist models
    'Checklist',
    'ChecklistItem',
    'QuestionBankItem',
    'DestinationCheckpoint',
    'DocumentImport',
    # Idea Pipeline models
    'IdeaPipeline',
    'KillChecklist',
    'KillCriterion',
    'KillSession',
    'KillAnswer',
    'KillChecklistSuggestion',
    'IdeaSourceAnalysis',
    'MistakeLog',
    # Research models
    'ChecklistAnalysis',
    'ChecklistAnswer',
    'ResearchTemplate',
    'ResearchProject',
    'WorkSession',
    'ResearchMetrics',
    'ResearchLog',
    'FreeResearchQuestion',
    'ResearchSettings',
    # Research Reopening models
    'ResearchReopening',
    # AI Check models
    'AICheckRun',
    'AICheckSource',
    'AICheckEvidence',
    # Sector models
    'Sector',
    'SectorAnalysis',
    'SectorResearchSection',
    'SectorResearchSource',
    'SectorResearchSnippet',
    'SectorSection',
    'SectorNote',
    # Journal models
    'DecisionJournal',
    'JournalEntry',
    'JournalAttachment',
    'ThesisEvolution',
    'LearningNote',
    'EntryLabel',
    'JournalTemplate',
    'InvestmentPostMortem',
    'PatternRecognition',
    # Portfolio models
    'ExchangeRate',
    'CorporateAction',
    'Transaction',
    'PortfolioPosition',
    'calculate_fifo_cost_basis',
    'update_portfolio_position',
    # Background task
    'BackgroundTask',
    # Scheduled (beat) job run history
    'ScheduledJobRun',
    'UserMonitorSetting',
    'ExitRuleTrigger',
    'TradeIntent',
    'SellIntent',
    'BuyIntent',
    'IntentTranche',
    'IntentTrancheChange',
    'BuyZoneEpisode',
    'ResearchEffectivenessDismissal',
    # AI Intelligence models
    'ResearchOutcome',
    'AIInsight',
    'EmbeddingStore',
    # Configuration models
    'SystemConfig',
    'InvestorProfile',
    'UserInvestmentProfile',
    # Prompt Management models
    'PromptUsageLog',
    # AI Research Feedback models
    'AIResearchFeedback',
    # Bias Check models
    'BiasCheckResult',
    # Portfolio Insight models
    'PortfolioUIInsight',
    # Market Sweep models
    'MarketSweep',
    'MarketSweepCompany',
    'MarketSweepDecision',
    'CompanySweepLink',
    # User AI Preferences
    'UserAIPreference',
    # Companion knowledge index
    'KnowledgeChunk',
]
