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
AI Configuration - Single source of truth for all AI settings

This module provides centralized configuration for all AI providers and models.
Change models globally via environment variables without editing code.

Usage:
    from app.services.ai.config import get_ai_config, AIProvider, AIModel, AITaskType
    
    config = get_ai_config()
    
    # Check provider availability
    if config.is_provider_available(AIProvider.CLAUDE):
        # Use Claude for quality tasks
        
    # Get best model for a task
    model = config.get_model_for_task(AITaskType.THESIS_ANALYSIS)

Environment Variables:
    GEMINI_API_KEY      - Google Gemini API key
    ANTHROPIC_API_KEY   - Anthropic Claude API key  
    OPENAI_API_KEY      - OpenAI API key (optional)
    DEEPSEEK_API_KEY    - DeepSeek API key (optional)
    
    AI_DEFAULT_MODEL    - Default model (default: gemini-3.8-flash)
    AI_QUALITY_MODEL    - Model for quality tasks (default: gemini-3.8-flash)
    AI_FAST_MODEL       - Model for fast tasks (default: gemini-3.8-flash)
    AI_PREFER_CLAUDE    - Use Claude for reasoning tasks (default: true)
"""

import os
import logging
from enum import Enum
from typing import Optional
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)


class AIProvider(Enum):
    """Available AI providers"""
    GEMINI = "gemini"
    CLAUDE = "claude"
    OPENAI = "openai"
    DEEPSEEK = "deepseek"

class AIModel(Enum):
    """
    Available AI models with their provider mapping.

    Each model is a tuple of (model_id, provider).
    Access via: model.model_id, model.provider

    Updated: October 2026 - Includes Gemini 4.x, 3.x and 2.5.x series
    """
    # Gemini 4.x
    GEMINI_4_CARBON = ("gemini-4-carbon", AIProvider.GEMINI)           # Frontier model; thinking counts toward max_output_tokens

    # Gemini 3.x (stable)
    GEMINI_38_FLASH = ("gemini-3.8-flash", AIProvider.GEMINI)          # Default Flash
    GEMINI_36_FLASH = ("gemini-3.6-flash", AIProvider.GEMINI)
    GEMINI_35_FLASH_LITE = ("gemini-3.5-flash-lite", AIProvider.GEMINI) # Cheapest 3.x

    # Gemini 3.x (Preview)
    GEMINI_3_FLASH = ("gemini-3-flash-preview", AIProvider.GEMINI)      # Legacy per Google; kept selectable
    GEMINI_3_PRO = ("gemini-3.1-pro-preview", AIProvider.GEMINI)        # Latest Pro for agentic workflows

    # Gemini 2.5 models (Stable)
    GEMINI_FLASH_25 = ("gemini-2.5-flash", AIProvider.GEMINI)           # Stable version - fast & intelligent
    GEMINI_PRO_25 = ("gemini-2.5-pro", AIProvider.GEMINI)               # Best quality
    GEMINI_FLASH_LITE_25 = ("gemini-2.5-flash-lite", AIProvider.GEMINI) # High-throughput, cost-optimized

    # Gemini aliases (auto-update to latest) - RECOMMENDED
    GEMINI_FLASH_LATEST = ("gemini-flash-latest", AIProvider.GEMINI)    # Recommended default - always latest Flash
    GEMINI_PRO_LATEST = ("gemini-pro-latest", AIProvider.GEMINI)        # Alias: latest Pro version

    # Claude models
    CLAUDE_SONNET_5 = ("claude-sonnet-5", AIProvider.CLAUDE)          # Default Claude; AI check: Gather/Extract
    CLAUDE_OPUS_5 = ("claude-opus-5", AIProvider.CLAUDE)              # Best quality; AI check: Analyze

    # OpenAI models (for future use)
    GPT4 = ("gpt-4", AIProvider.OPENAI)
    GPT4_TURBO = ("gpt-4-turbo", AIProvider.OPENAI)
    GPT4O = ("gpt-4o", AIProvider.OPENAI)
    GPT35_TURBO = ("gpt-3.5-turbo", AIProvider.OPENAI)

    # DeepSeek models
    # DeepSeek V4 (deepseek-chat / deepseek-reasoner were retired on 2026-07-24; both pointed at V4 Flash)
    DEEPSEEK_FLASH = ("deepseek-flash", AIProvider.DEEPSEEK)
    DEEPSEEK_V4_PRO = ("deepseek-v4-pro", AIProvider.DEEPSEEK)
    DEEPSEEK_V3 = ("deepseek-flash", AIProvider.DEEPSEEK)   # alias of DEEPSEEK_FLASH, kept for old callers
    DEEPSEEK_R1 = ("deepseek-flash", AIProvider.DEEPSEEK)   # alias of DEEPSEEK_FLASH, kept for old callers
    
    def __init__(self, model_id: str, provider: AIProvider):
        self.model_id = model_id
        self.provider = provider
    
    @classmethod
    def from_string(cls, model_name: str) -> 'AIModel':
        """
        Parse model name string to AIModel enum.

        Args:
            model_name: Model identifier string

        Returns:
            Matching AIModel or default (GEMINI_38_FLASH)
        """
        model_map = {
            # Gemini 4.x / 3.x (stable)
            'gemini-4-carbon': cls.GEMINI_4_CARBON,
            'gemini-4-argon': cls.GEMINI_4_CARBON,  # Retired by the API; saved preferences still resolve
            'gemini-3.8-flash': cls.GEMINI_38_FLASH,
            'gemini-3.6-flash': cls.GEMINI_36_FLASH,
            'gemini-3.5-flash-lite': cls.GEMINI_35_FLASH_LITE,

            # Gemini 3.x (Preview)
            'gemini-3-flash-preview': cls.GEMINI_3_FLASH,
            'gemini-3-flash': cls.GEMINI_3_FLASH,  # Alias
            'gemini-3.1-pro-preview': cls.GEMINI_3_PRO,
            'gemini-3.1-pro': cls.GEMINI_3_PRO,  # Alias
            # Retired by the API (404s). Kept as an alias so any stored string
            # or stale config resolves to the current Pro instead of failing.
            'gemini-3-pro-preview': cls.GEMINI_3_PRO,
            'gemini-3-pro': cls.GEMINI_3_PRO,  # Alias

            # Gemini 2.5.x (Stable)
            'gemini-2.5-flash': cls.GEMINI_FLASH_25,
            'gemini-2.5-pro': cls.GEMINI_PRO_25,
            'gemini-2.5-flash-lite': cls.GEMINI_FLASH_LITE_25,

            # Gemini aliases (auto-update)
            'gemini-flash-latest': cls.GEMINI_FLASH_LATEST,
            'gemini-pro-latest': cls.GEMINI_PRO_LATEST,

            # Custom aliases (not official Google aliases)
            'gemini-3-latest': cls.GEMINI_38_FLASH,  # Custom: latest Gemini 3

            # Retired by the API (404s). Kept as aliases so any stored string
            # or stale config resolves to a live model instead of failing.
            'gemini-pro': cls.GEMINI_PRO_LATEST,
            'gemini-2.0-flash': cls.GEMINI_38_FLASH,

            # Claude
            'claude-sonnet-5': cls.CLAUDE_SONNET_5,
            'claude-opus-5': cls.CLAUDE_OPUS_5,
            'claude-sonnet': cls.CLAUDE_SONNET_5,  # Alias
            'claude-opus': cls.CLAUDE_OPUS_5,  # Alias
            # Retired by the API (Haiku 3.5 Feb 2026, Sonnet 4 / Opus 4 June 2026).
            # Kept as aliases so stored strings resolve to a served model.
            'claude-haiku': cls.CLAUDE_SONNET_5,
            'claude-3-5-haiku': cls.CLAUDE_SONNET_5,
            'claude-3-5-haiku-20241022': cls.CLAUDE_SONNET_5,
            'claude-sonnet-4': cls.CLAUDE_SONNET_5,
            'claude-sonnet-4-20250514': cls.CLAUDE_SONNET_5,
            'claude-opus-4': cls.CLAUDE_OPUS_5,
            'claude-opus-4-20250514': cls.CLAUDE_OPUS_5,

            # OpenAI
            'gpt-4': cls.GPT4,
            'gpt-4-turbo': cls.GPT4_TURBO,
            'gpt-4o': cls.GPT4O,
            'gpt-3.5-turbo': cls.GPT35_TURBO,

            # DeepSeek
            'deepseek-flash': cls.DEEPSEEK_FLASH,
            'deepseek-v4-flash': cls.DEEPSEEK_FLASH,
            'deepseek-v4-pro': cls.DEEPSEEK_V4_PRO,
            'deepseek-chat': cls.DEEPSEEK_FLASH,
            'deepseek-v3': cls.DEEPSEEK_FLASH,
            'deepseek': cls.DEEPSEEK_FLASH,  # Alias: default DeepSeek model
            'deepseek-reasoner': cls.DEEPSEEK_FLASH,
            'deepseek-r1': cls.DEEPSEEK_FLASH,
        }
        
        result = model_map.get(model_name.lower())
        if result is None:
            logger.warning(f"Unknown model '{model_name}', using default GEMINI_38_FLASH")
            return cls.GEMINI_38_FLASH
        return result

class AITaskType(Enum):
    """
    Task types for intelligent provider/model routing.
    
    The AI service uses these to automatically select the best
    provider and model for each type of task.
    """
    # High-quality reasoning tasks -> Claude preferred
    THESIS_ANALYSIS = "thesis_analysis"
    PATTERN_EXPLANATION = "pattern_explanation"
    DECISION_REVIEW = "decision_review"
    INSIGHT_GENERATION = "insight_generation"
    WARNING_GENERATION = "warning_generation"
    
    # Cost-effective tasks -> Gemini preferred
    DOCUMENT_QA = "document_qa"
    SUMMARIZATION = "summarization"
    TEXT_EXTRACTION = "text_extraction"
    EMBEDDING_GENERATION = "embedding_generation"
    
    # General tasks -> Use default model
    GENERAL = "general"
    CHECKLIST_ANALYSIS = "checklist_analysis"
    JOURNAL_ANALYSIS = "journal_analysis"
    SECTOR_ANALYSIS = "sector_analysis"

    # Argos tasks -> Gemini preferred (cost-effective, good enough)
    ARGOS_RELEVANCE_SCORING = "argos_relevance_scoring"
    ARGOS_EXPLANATION = "argos_explanation"

    # Bias check -> Gemini Pro preferred (nuanced analysis)
    BIAS_CHECK = "bias_check"

    # Checkpoint analysis -> Default model (daily batch, cost-effective)
    CHECKPOINT_ANALYSIS = "checkpoint_analysis"

class EmbeddingProvider(Enum):
    """Available embedding providers (separate from text generation)"""
    LOCAL = "local"       # Sentence Transformers - free, offline
    OPENAI = "openai"     # OpenAI API
    GEMINI = "gemini"     # Google Gemini API
    VOYAGE = "voyage"     # Voyage AI (Anthropic recommended)
    COHERE = "cohere"     # Cohere API
    TFIDF = "tfidf"       # Fallback - always works

# Default embedding provider priority — API providers only, everywhere.
#
# LOCAL (sentence-transformers) is deliberately absent. It loads PyTorch into
# whichever process embeds, ~1.3GB resident *per process* — 2 gunicorn workers
# plus the Celery worker. Dev used to prefer it for offline work, but that made
# local embeddings incomparable with production's: vectors from different models
# occupy different spaces even at the same 768 dims, so a locally-indexed chunk
# scored against a Gemini query is noise. One provider everywhere keeps stored
# vectors and query vectors in the same space.
#
# TFIDF stays last as the no-dependency fallback when no API key is configured.
# The LOCAL provider class still exists and can be selected explicitly.
DEFAULT_EMBEDDING_PRIORITY = [
    EmbeddingProvider.GEMINI,
    EmbeddingProvider.OPENAI,
    EmbeddingProvider.VOYAGE,
    EmbeddingProvider.COHERE,
    EmbeddingProvider.TFIDF,
]

# Task categories for routing decisions
QUALITY_TASKS = {
    AITaskType.THESIS_ANALYSIS,
    AITaskType.PATTERN_EXPLANATION,
    AITaskType.DECISION_REVIEW,
    AITaskType.INSIGHT_GENERATION,
    AITaskType.WARNING_GENERATION,
}

FAST_TASKS = {
    AITaskType.DOCUMENT_QA,
    AITaskType.SUMMARIZATION,
    AITaskType.TEXT_EXTRACTION,
    AITaskType.EMBEDDING_GENERATION,
}


@dataclass
class AIConfig:
    """
    AI configuration with environment variable support.
    
    This class holds all AI-related configuration and provides
    intelligent model selection based on task type.
    """
    
    # API Keys
    gemini_api_key: Optional[str] = None
    claude_api_key: Optional[str] = None
    openai_api_key: Optional[str] = None
    deepseek_api_key: Optional[str] = None
    
    # Model configuration
    default_model: AIModel = AIModel.GEMINI_38_FLASH
    quality_model: AIModel = AIModel.GEMINI_38_FLASH
    fast_model: AIModel = AIModel.GEMINI_38_FLASH
    
    # Default generation parameters
    default_temperature: float = 0.7
    default_max_tokens: int = 2000
    
    # Routing preferences
    prefer_claude_for_reasoning: bool = True
    
    # Timeout settings (seconds)
    default_timeout: int = 180
    fast_timeout: int = 60
    
    # Embedding API keys
    voyage_api_key: Optional[str] = None
    cohere_api_key: Optional[str] = None
    
    # Embedding configuration
    embedding_cache_enabled: bool = True
    embedding_cache_dir: str = "instance/embedding_cache"
    
    @classmethod
    def from_env(cls) -> 'AIConfig':
        """
        Load configuration from environment variables.
        
        Returns:
            AIConfig instance populated from environment
        """
        config = cls()
        
        # Load API Keys
        config.gemini_api_key = os.getenv('GEMINI_API_KEY')
        config.claude_api_key = os.getenv('ANTHROPIC_API_KEY')
        config.openai_api_key = os.getenv('OPENAI_API_KEY')
        config.deepseek_api_key = os.getenv('DEEPSEEK_API_KEY')
        
        config.voyage_api_key = os.getenv('VOYAGE_API_KEY')
        config.cohere_api_key = os.getenv('COHERE_API_KEY')
        
        # Load model preferences from environment
        default_model_name = os.getenv('AI_DEFAULT_MODEL', 'gemini-3.8-flash')
        config.default_model = AIModel.from_string(default_model_name)

        quality_model_name = os.getenv('AI_QUALITY_MODEL', 'gemini-3.8-flash')
        config.quality_model = AIModel.from_string(quality_model_name)

        fast_model_name = os.getenv('AI_FAST_MODEL', 'gemini-3.8-flash')
        config.fast_model = AIModel.from_string(fast_model_name)

        # Load routing preferences
        config.prefer_claude_for_reasoning = os.getenv(
            'AI_PREFER_CLAUDE', 'true'
        ).lower() in ('true', '1', 'yes')
        
        config.embedding_cache_enabled = os.getenv(
            'EMBEDDING_CACHE_ENABLED', 'true'
        ).lower() in ('true', '1', 'yes')
        config.embedding_cache_dir = os.getenv(
            'EMBEDDING_CACHE_DIR', 'instance/embedding_cache'
        )
        # Load generation parameters
        try:
            config.default_temperature = float(os.getenv('AI_DEFAULT_TEMPERATURE', '0.7'))
        except ValueError:
            config.default_temperature = 0.7
            
        try:
            config.default_max_tokens = int(os.getenv('AI_DEFAULT_MAX_TOKENS', '2000'))
        except ValueError:
            config.default_max_tokens = 2000
        
        # Log configuration
        logger.info(f"AI Config loaded: default={config.default_model.model_id}, "
                   f"quality={config.quality_model.model_id}, "
                   f"gemini={'✓' if config.gemini_api_key else '✗'}, "
                   f"claude={'✓' if config.claude_api_key else '✗'}, "
                   f"deepseek={'✓' if config.deepseek_api_key else '✗'}")
        
        return config
    
    def is_provider_available(self, provider: AIProvider) -> bool:
        """
        Check if a provider is configured with an API key.
        
        Args:
            provider: The AIProvider to check
            
        Returns:
            True if the provider has an API key configured
        """
        if provider == AIProvider.GEMINI:
            return bool(self.gemini_api_key)
        elif provider == AIProvider.CLAUDE:
            return bool(self.claude_api_key)
        elif provider == AIProvider.OPENAI:
            return bool(self.openai_api_key)
        elif provider == AIProvider.DEEPSEEK:
            return bool(self.deepseek_api_key)
        return False
    
    def get_available_providers(self) -> list[AIProvider]:
        """
        Get list of all available (configured) providers.
        
        Returns:
            List of AIProvider enums that have API keys
        """
        available = []
        for provider in AIProvider:
            if self.is_provider_available(provider):
                available.append(provider)
        return available
    
    def get_model_for_task(self, task: AITaskType) -> AIModel:
        """
        Get the best model for a given task type.
        
        Implements intelligent routing:
        - Quality tasks -> Claude (if available) or quality_model
        - Fast tasks -> fast_model
        - General tasks -> default_model
        
        Args:
            task: The type of task to perform
            
        Returns:
            Best AIModel for the task
        """
        # Quality tasks - prefer Claude for reasoning
        if task in QUALITY_TASKS:
            if self.prefer_claude_for_reasoning and self.claude_api_key:
                return AIModel.CLAUDE_SONNET_5
            return self.quality_model
        
        # Fast tasks - use fast model
        if task in FAST_TASKS:
            return self.fast_model
        
        # Default for other tasks
        return self.default_model
    
    # ============================================================
    # Embedding Provider Methods
    # ============================================================
    
    def is_embedding_provider_available(self, provider: 'EmbeddingProvider') -> bool:
        """Check if an embedding provider is available."""
        if provider == EmbeddingProvider.LOCAL:
            try:
                import sentence_transformers
                return True
            except ImportError:
                return False
        elif provider == EmbeddingProvider.OPENAI:
            return bool(self.openai_api_key)
        elif provider == EmbeddingProvider.GEMINI:
            return bool(self.gemini_api_key)
        elif provider == EmbeddingProvider.VOYAGE:
            return bool(self.voyage_api_key)
        elif provider == EmbeddingProvider.COHERE:
            return bool(self.cohere_api_key)
        elif provider == EmbeddingProvider.TFIDF:
            try:
                import sklearn
                return True
            except ImportError:
                return False
        return False
    
# ============================================================
# Singleton Configuration Instance
# ============================================================

_config: Optional[AIConfig] = None


# Symbolic tiers a prompt YAML can name instead of a concrete model id.
# Hardcoding ids in ~20 prompt files made retiring a model a sweep across all of
# them; naming a tier keeps the id in AIConfig, where one edit moves everything.
MODEL_TIERS = ('default', 'quality', 'fast')


def resolve_model_name(name: str) -> 'AIModel':
    """Resolve a prompt's ``model`` field to an AIModel.

    Accepts a tier (``default`` / ``quality`` / ``fast``), which is looked up on
    the active config, or a concrete model id / alias.

    Raises ValueError or KeyError for anything unrecognised, matching
    ``AIModel.from_string`` so callers keep one error path.
    """
    key = (name or '').strip().lower()
    if key in MODEL_TIERS:
        return getattr(get_ai_config(), f'{key}_model')
    return AIModel.from_string(name)


def get_ai_config() -> AIConfig:
    """
    Get the singleton AI configuration instance.
    
    Creates the instance on first call, returns cached instance after.
    
    Returns:
        AIConfig singleton instance
    """
    global _config
    if _config is None:
        _config = AIConfig.from_env()
    return _config
