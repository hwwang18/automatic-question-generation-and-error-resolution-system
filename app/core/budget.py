"""Conservative request budget shared by prompt builders and model clients.

UTF-8 bytes bound the token count for normal byte-based tokenizers. The JSON
representation includes framing, history and request metadata, and output tokens
are reserved separately. This intentionally trades capacity for safety.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Sequence


class PromptBudgetExceeded(ValueError):
    """The complete request cannot fit the configured context budget."""


@dataclass(frozen=True)
class PromptBudget:
    context_limit: int = 32768
    output_reserve: int = 4096

    def __post_init__(self):
        if self.context_limit <= 0 or not 0 < self.output_reserve < self.context_limit:
            raise ValueError("Invalid context limit or output reserve")

    def estimate(self, system_prompt: str, user_prompt: str, *, history: Sequence[dict] = (), metadata: Any = None) -> int:
        request = {"messages": [{"role": "system", "content": system_prompt}, *history,
                                {"role": "user", "content": user_prompt}],
                   "metadata": metadata, "max_tokens": self.output_reserve}
        return len(json.dumps(request, ensure_ascii=False, separators=(',', ':'), default=str).encode('utf-8')) + self.output_reserve

    def fits(self, system_prompt: str, user_prompt: str, *, history: Sequence[dict] = (), metadata: Any = None) -> bool:
        return self.estimate(system_prompt, user_prompt, history=history, metadata=metadata) <= self.context_limit

    def require(self, system_prompt: str, user_prompt: str, *, history: Sequence[dict] = (), metadata: Any = None) -> None:
        count = self.estimate(system_prompt, user_prompt, history=history, metadata=metadata)
        if count > self.context_limit:
            raise PromptBudgetExceeded(f"Prompt budget exceeded: {count} > {self.context_limit}")


def request_metadata(llm: Any, temperature: float) -> dict:
    """Metadata used in the wire request, shared with callers planning prompts."""
    return {"model": getattr(llm, "model", "deepseek-chat"),
            "temperature": temperature, "response_format": {"type": "json_object"},
            "stream": False}


def fits_request(llm: Any, system_prompt: str, user_prompt: str, temperature: float = 0.2) -> bool:
    budget = getattr(llm, "budget", None) or PromptBudget()
    return budget.fits(system_prompt, user_prompt, metadata=request_metadata(llm, temperature))
