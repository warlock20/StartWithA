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

import os
from dotenv import load_dotenv

basedir = os.path.abspath(os.path.dirname(__file__))

# Load .env only in local development. 
# Railway injects variables directly into the environment.
if os.path.exists(os.path.join(basedir, '.env')):
    load_dotenv(os.path.join(basedir, '.env'))

class Config:
    """Production configuration."""
    
    # 1. SECURITY: Secret Key
    SECRET_KEY = os.environ.get('SECRET_KEY') or 'change-this-in-railway-dashboard'

    # 2. DATABASE: Handle Railway Postgres URL Fix
    _db_url = os.environ.get('DATABASE_URL')
    if _db_url and _db_url.startswith("postgres://"):
        # SQLAlchemy requires 'postgresql://' instead of 'postgres://'
        _db_url = _db_url.replace("postgres://", "postgresql://", 1)
    
    SQLALCHEMY_DATABASE_URI = _db_url or 'sqlite:///' + os.path.join(basedir, 'app.db')
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ENGINE_OPTIONS = {
        'pool_size': 5,
        'max_overflow': 10,
        'pool_recycle': 300,
        'pool_timeout': 20,
        'pool_pre_ping': True,
    }
    if SQLALCHEMY_DATABASE_URI.startswith('postgresql'):
        # now_utc() writes aware UTC datetimes into naive `timestamp` columns and
        # app/utils/time_utils.py reads them back as UTC. Postgres converts an aware
        # value using the session TimeZone, so pin it to UTC: a server defaulting to
        # e.g. Europe/Berlin would otherwise store local wall-clock time.
        SQLALCHEMY_ENGINE_OPTIONS['connect_args'] = {'options': '-c timezone=UTC'}


    # 3. COOKIES & GDPR: Security settings for German/EU residency
    # Ensure this is TRUE in Railway to prevent session hijacking over non-HTTPS
    SESSION_COOKIE_SECURE = os.environ.get('SESSION_COOKIE_SECURE', 'True').lower() == 'true'
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = 'Lax'
    PERMANENT_SESSION_LIFETIME = 3600  # 1 hour
    
    # 4. API KEYS (No print statements in production logs!)
    GEMINI_API_KEY = os.environ.get('GEMINI_API_KEY')
    
    # 5. STORAGE: Persistent Volume Path
    # Note: On Railway, local files are deleted on restart. 
    # Use /app/instance/uploads and mount a Railway Volume there.
    UPLOAD_FOLDER = os.environ.get('UPLOAD_FOLDER') or os.path.join(basedir, 'instance', 'uploads')
    ALLOWED_EXTENSIONS = {'pdf', 'txt'}
    MAX_CONTENT_LENGTH = 100 * 1024 * 1024  # 100 MB
    
    # 6. CACHE: Use Redis for caching if available, otherwise fallback
    # Since you are using Redis for Celery, it's better to use it for cache too.
    CACHE_TYPE = "RedisCache" if os.environ.get('REDIS_URL') else "SimpleCache"
    CACHE_REDIS_URL = os.environ.get('REDIS_URL')
    CACHE_DEFAULT_TIMEOUT = 300 
    
    # 7. CELERY: Use Railway's Redis Service
    # Use REDIS_URL from environment; defaults to local for dev
    CELERY_BROKER_URL = os.environ.get('REDIS_URL') or 'redis://localhost:6379/0'
    CELERY_RESULT_BACKEND = os.environ.get('REDIS_URL') or 'redis://localhost:6379/0'

    # 8. BUSINESS LOGIC
    DEFAULT_USER_TIER = os.environ.get('DEFAULT_USER_TIER', 'amateur')

    # 8b. BRAND: Single source of truth for the product name/tagline.
    # Defined once here so the name can be changed in one place.
    APP_NAME = os.environ.get('APP_NAME', 'Start with A')
    APP_TAGLINE = os.environ.get('APP_TAGLINE', 'Research every company. Miss nothing.')

    # 9. AUTH0 CONFIGURATION
    AUTH0_DOMAIN = os.environ.get('AUTH0_DOMAIN')
    AUTH0_CLIENT_ID = os.environ.get('AUTH0_CLIENT_ID')
    AUTH0_CLIENT_SECRET = os.environ.get('AUTH0_CLIENT_SECRET')

    # Auto-detect callback URL from Railway's PUBLIC_URL or explicit AUTH0_CALLBACK_URL
    # Railway provides RAILWAY_PUBLIC_DOMAIN and RAILWAY_STATIC_URL
    _public_domain = os.environ.get('RAILWAY_PUBLIC_DOMAIN') or os.environ.get('RAILWAY_STATIC_URL')
    if _public_domain:
        # Railway detected — use HTTPS callback
        _callback_base = f'https://{_public_domain}' if not _public_domain.startswith('http') else _public_domain
        AUTH0_CALLBACK_URL = os.environ.get('AUTH0_CALLBACK_URL') or f'{_callback_base}/auth/callback'
    else:
        # Local development
        AUTH0_CALLBACK_URL = os.environ.get('AUTH0_CALLBACK_URL') or 'http://localhost:5000/auth/callback'

    # 9b. DEMO MODE & AUTH0 DETECTION
    DEMO_MODE = os.environ.get('DEMO_MODE', 'false').lower() == 'true'
    AUTH0_CONFIGURED = bool(
        AUTH0_DOMAIN
        and AUTH0_CLIENT_ID
        and AUTH0_CLIENT_SECRET
        and AUTH0_DOMAIN != 'your-tenant.auth0.com'
    )

    # 9c. AI ASSIST TIMEOUTS
    # Single source of truth for how long an AI Research Assistant analysis may
    # run. The Celery soft limit and the browser's poll budget are both derived
    # from AI_ASSIST_SOFT_TIME_LIMIT so the two sides give up at the same point:
    # if the client quits first the finished answer is stranded, and if the
    # worker quits first the user waits on a task that is already dead.
    #
    # Sized from observed runs — the slowest completed analysis took 272s after
    # waiting 5-36s for a worker. Raise it if grounded fact-checks get slower.
    AI_ASSIST_SOFT_TIME_LIMIT = int(os.environ.get('AI_ASSIST_SOFT_TIME_LIMIT', 420))
    # Hard limit: the grace period after the soft limit in which the task can
    # still record a clean failure before Celery kills the worker process.
    AI_ASSIST_HARD_TIME_LIMIT = int(
        os.environ.get('AI_ASSIST_HARD_TIME_LIMIT', AI_ASSIST_SOFT_TIME_LIMIT + 60)
    )

    # 9c-2. COMPANION TIMEOUTS
    # How long one companion answer may run. A question is several model calls in a row, and
    # Gemini 4 Carbon can think for minutes. The browser waits COMPANION_WAIT_SECONDS: slightly
    # longer than the hard limit, so it shows the server's answer or error, not its own timeout.
    COMPANION_SOFT_TIME_LIMIT = int(os.environ.get('COMPANION_SOFT_TIME_LIMIT', 600))
    COMPANION_HARD_TIME_LIMIT = COMPANION_SOFT_TIME_LIMIT + 60
    COMPANION_WAIT_SECONDS = COMPANION_HARD_TIME_LIMIT + 30

    # 9c-3. KILL CRITERION SUGGESTION TIMEOUTS
    # One model call, so less time than a companion answer. The status endpoint calls a task dead
    # after the stall limit (the hard limit plus time in the queue), and the page waits past that.
    KILL_CRITERION_SOFT_TIME_LIMIT = int(os.environ.get('KILL_CRITERION_SOFT_TIME_LIMIT', 300))
    KILL_CRITERION_HARD_TIME_LIMIT = KILL_CRITERION_SOFT_TIME_LIMIT + 30
    KILL_CRITERION_STALL_SECONDS = KILL_CRITERION_HARD_TIME_LIMIT + 150
    KILL_CRITERION_WAIT_SECONDS = KILL_CRITERION_STALL_SECONDS + 30

    # 9d. AI CHECK RUN CAP
    # AI check runs are large (hundreds of thousands of tokens), so they are not
    # charged to the per-user AI token budget; instead each user may start at
    # most this many runs in any rolling 30-day window.
    AI_CHECK_MONTHLY_RUN_LIMIT = int(os.environ.get('AI_CHECK_MONTHLY_RUN_LIMIT', 20))
    # Contact address sent in the User-Agent when the AI check downloads web sources (SEC requires one).
    AI_CHECK_FETCH_CONTACT = os.environ.get('AI_CHECK_FETCH_CONTACT', '')
    # When Extract runs on Claude, let Claude fetch web sources itself with web_fetch (v1 behaviour)
    # instead of us downloading them. Off: every provider reads our own download.
    AI_CHECK_CLAUDE_WEB_FETCH = os.environ.get('AI_CHECK_CLAUDE_WEB_FETCH', 'true').lower() not in ('false', '0', 'no')

    # 10. RATE LIMITING: Protection against brute force and abuse
    # Uses Redis if available, otherwise in-memory storage
    # Specific rate limits are defined in app/constants.py
    RATELIMIT_STORAGE_URI = os.environ.get('REDIS_URL') or 'memory://'
    RATELIMIT_STRATEGY = 'fixed-window'
    RATELIMIT_DEFAULT = '200 per minute'
    RATELIMIT_HEADERS_ENABLED = True

    # The limiter runs in preprocess_request, so a Redis hiccup took down every
    # route: a connection idled out by the provider surfaced as
    # "BrokenPipeError -> ConnectionError" and flask-limiter re-raises storage
    # errors by default, turning it into a 500 on requests as ordinary as
    # GET /dashboard/.
    #
    # health_check_interval retires a stale connection before it is used rather
    # than discovering it mid-command; keepalive stops idle sockets being reaped
    # silently. Redis-only — the memory:// backend takes no client kwargs.
    RATELIMIT_STORAGE_OPTIONS = {
        'health_check_interval': 30,
        'socket_keepalive': True,
        'socket_connect_timeout': 5,
        'socket_timeout': 5,
        'retry_on_timeout': True,
    } if os.environ.get('REDIS_URL') else {}

    # Degrade instead of failing: fall back to in-memory counters when the store
    # is unreachable (flask-limiter probes it and switches back on recovery).
    # Rate limiting is a protection mechanism, not a serving dependency — failing
    # open beats 500-ing the whole site.
    RATELIMIT_IN_MEMORY_FALLBACK_ENABLED = True
    RATELIMIT_SWALLOW_ERRORS = True