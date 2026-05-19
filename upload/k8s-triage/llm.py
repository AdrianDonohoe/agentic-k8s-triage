"""
llm.py — Factory that returns a configured LangChain chat model.
Supports Groq, OpenAI, and DeepSeek.  Switch via LLM_PROVIDER env var.
"""
from __future__ import annotations

from functools import lru_cache

from langchain_core.language_models import BaseChatModel

import config


@lru_cache(maxsize=1)
def get_llm() -> BaseChatModel:
    """Return a cached LangChain chat model instance."""
    provider = config.LLM_PROVIDER.lower()

    if provider == "groq":
        from langchain_groq import ChatGroq
        return ChatGroq(
            api_key=config.GROQ_API_KEY,
            model=config.GROQ_MODEL,
            temperature=config.LLM_TEMPERATURE,
        )

    if provider == "openai":
        from langchain_openai import ChatOpenAI
        return ChatOpenAI(
            api_key=config.OPENAI_API_KEY,
            model=config.OPENAI_MODEL,
            temperature=config.LLM_TEMPERATURE,
        )

    if provider == "deepseek":
        # DeepSeek exposes an OpenAI-compatible API
        from langchain_openai import ChatOpenAI
        return ChatOpenAI(
            api_key=config.OPENAI_API_KEY,  # reuse key slot or add DEEPSEEK_API_KEY
            model=config.DEEPSEEK_MODEL,
            base_url="https://api.deepseek.com/v1",
            temperature=config.LLM_TEMPERATURE,
        )

    raise ValueError(f"Unknown LLM_PROVIDER: {provider!r}. Choose groq | openai | deepseek")


@lru_cache(maxsize=1)
def get_structured_llm() -> BaseChatModel:
    """
    Return a model suited for structured JSON output (json_mode).
    For Groq, uses GROQ_FAST_MODEL (a non-reasoning model) because reasoning
    models like qwen-qwq-32b generate long chain-of-thought that causes Groq
    to return json_validate_failed with failed_generation: ''.
    For other providers, falls back to the main model.
    """
    provider = config.LLM_PROVIDER.lower()
    if provider == "groq":
        from langchain_groq import ChatGroq
        return ChatGroq(
            api_key=config.GROQ_API_KEY,
            model=config.GROQ_FAST_MODEL,
            temperature=config.LLM_TEMPERATURE,
        )
    return get_llm()
