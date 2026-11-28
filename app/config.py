import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

# Values pasted into a hosting dashboard (Vercel, Render) often pick up a stray
# tab, space or newline. Strip them so a pasted secret or ID still works.
for _k, _v in list(os.environ.items()):
    if _k.startswith(("OPENROUTER_", "COGNITO_", "SETUHAUL_", "LLM_", "RATE_", "TURN_", "MAX_",
                      "COORDINATOR_", "DEFAULT_COUNTRY")) and _v != _v.strip():
        os.environ[_k] = _v.strip()

OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY")
OPENROUTER_BASE_URL = os.environ.get("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")
OPENROUTER_MODEL = os.environ.get("OPENROUTER_MODEL", "anthropic/claude-3.5-sonnet")
# Optional cheaper model for pure small talk ("thanks", "ok"). Unset = always OPENROUTER_MODEL.
OPENROUTER_MODEL_FAST = os.environ.get("OPENROUTER_MODEL_FAST") or None

# LLM cost / resilience guards
LLM_MAX_TOKENS = int(os.environ.get("LLM_MAX_TOKENS", "700"))          # per completion
TURN_TOKEN_BUDGET = int(os.environ.get("TURN_TOKEN_BUDGET", "40000"))  # prompt+completion per driver turn
LLM_MAX_RETRIES = int(os.environ.get("LLM_MAX_RETRIES", "3"))          # SDK exponential backoff
LLM_TIMEOUT_S = float(os.environ.get("LLM_TIMEOUT_S", "60"))

# Rate limits (in-memory, per process; put Cloudflare / an API gateway in front for real traffic)
RATE_LOGIN_PER_IP = os.environ.get("RATE_LOGIN_PER_IP", "10/300")      # 10 attempts per 5 min
RATE_LOGIN_PER_USER = os.environ.get("RATE_LOGIN_PER_USER", "5/300")
RATE_CHAT_PER_DRIVER = os.environ.get("RATE_CHAT_PER_DRIVER", "20/60")  # 20 messages per minute
MAX_MESSAGE_CHARS = int(os.environ.get("MAX_MESSAGE_CHARS", "2000"))

# Cognito group whose members may use the coordinator console (/ops).
COORDINATOR_GROUP = os.environ.get("COORDINATOR_GROUP", "coordinators")

# Amazon Cognito: drivers sign in with phone number + password.
# The backend calls Cognito's public auth API and verifies tokens against the
# pool's public JWKS, so no AWS credentials are needed at runtime.
COGNITO_REGION = os.environ.get("COGNITO_REGION")
COGNITO_USER_POOL_ID = os.environ.get("COGNITO_USER_POOL_ID")
COGNITO_CLIENT_ID = os.environ.get("COGNITO_CLIENT_ID")
COGNITO_CLIENT_SECRET = os.environ.get("COGNITO_CLIENT_SECRET")

# Default country code applied when a driver types a bare 10-digit number.
DEFAULT_COUNTRY_CODE = os.environ.get("DEFAULT_COUNTRY_CODE", "+91")
