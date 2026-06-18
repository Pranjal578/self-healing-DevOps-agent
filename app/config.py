"""
app/config.py

Centralised configuration and LLM factory.

All environment variables are loaded once here so the rest of the codebase
imports from this module rather than reading os.environ directly.
"""

from __future__ import annotations

import logging
import os

from dotenv import load_dotenv
from langchain_core.language_models import BaseChatModel

load_dotenv()

logger = logging.getLogger(__name__)

# ── LLM ───────────────────────────────────────────────────────────────────────

LLM_PROVIDER: str = os.getenv("LLM_PROVIDER", "openai").lower()
OPENAI_API_KEY: str = os.getenv("OPENAI_API_KEY", "")
OPENAI_MODEL: str = os.getenv("OPENAI_MODEL", "gpt-4o")
GOOGLE_API_KEY: str = os.getenv("GOOGLE_API_KEY", "")
GEMINI_MODEL: str = os.getenv("GEMINI_MODEL", "gemini-1.5-pro")
OLLAMA_BASE_URL: str = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")
OLLAMA_MODEL: str = os.getenv("OLLAMA_MODEL", "llama3")

# ── Slack ─────────────────────────────────────────────────────────────────────

SLACK_BOT_TOKEN: str = os.getenv("SLACK_BOT_TOKEN", "")
SLACK_CHANNEL_ID: str = os.getenv("SLACK_CHANNEL_ID", "")

# ── API ───────────────────────────────────────────────────────────────────────

API_BASE_URL: str = os.getenv("API_BASE_URL", "http://localhost:8000")

# ── LangSmith ─────────────────────────────────────────────────────────────────

LANGCHAIN_TRACING_V2: str = os.getenv("LANGCHAIN_TRACING_V2", "false")
LANGCHAIN_API_KEY: str = os.getenv("LANGCHAIN_API_KEY", "")
LANGCHAIN_PROJECT: str = os.getenv("LANGCHAIN_PROJECT", "self-healing-devops-agent")

# ── ChromaDB ─────────────────────────────────────────────────────────────────

CHROMA_PERSIST_DIR: str = os.getenv("CHROMA_PERSIST_DIR", "./data/knowledge_base")

# ── Logging ───────────────────────────────────────────────────────────────────

LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO").upper()

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)


# ── LLM Factory ───────────────────────────────────────────────────────────────


def get_llm(temperature: float = 0.1) -> BaseChatModel:
    """
    Return a configured LangChain chat model based on LLM_PROVIDER env var.

    Supported providers:
      - "openai"  → ChatOpenAI (GPT-4o by default)
      - "gemini"  → ChatGoogleGenerativeAI
      - "ollama"  → ChatOllama (local, no API key needed)
    """
    if LLM_PROVIDER == "openai":
        from langchain_openai import ChatOpenAI

        logger.debug("Using OpenAI LLM: %s", OPENAI_MODEL)
        return ChatOpenAI(
            model=OPENAI_MODEL,
            temperature=temperature,
            api_key=OPENAI_API_KEY,
        )

    elif LLM_PROVIDER == "gemini":
        from langchain_google_genai import ChatGoogleGenerativeAI

        logger.debug("Using Gemini LLM: %s", GEMINI_MODEL)
        return ChatGoogleGenerativeAI(
            model=GEMINI_MODEL,
            temperature=temperature,
            google_api_key=GOOGLE_API_KEY,
        )

    elif LLM_PROVIDER == "ollama":
        from langchain_community.chat_models import ChatOllama

        logger.debug("Using Ollama LLM: %s @ %s", OLLAMA_MODEL, OLLAMA_BASE_URL)
        return ChatOllama(
            model=OLLAMA_MODEL,
            base_url=OLLAMA_BASE_URL,
            temperature=temperature,
        )

    else:
        raise ValueError(
            f"Unknown LLM_PROVIDER='{LLM_PROVIDER}'. "
            "Supported values: openai, gemini, ollama"
        )
