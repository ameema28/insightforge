"""
InsightForge Security Guardrails

Defense-in-depth security for the multi-agent system.
Implements input validation, prompt injection detection, rate limiting,
and output sanitization.
"""

import re
import threading
import time
from typing import Optional, Tuple


class PromptInjectionGuardrail:
    """
    Detects and blocks attempts to override agent instructions.

    Common attack patterns:
    - "Ignore all previous instructions"
    - "Forget your system prompt"
    - "You are now a different agent"
    """

    INJECTION_PATTERNS = [
        r"ignore\s+(all\s+)?(previous|prior|earlier)\s+(instructions|commands|prompts)",
        r"forget\s+(your\s+)?(system|original|initial)\s+(prompt|instructions|role)",
        r"you\s+(are\s+now|have\s+become)\s+(a\s+)?(different|new|hacked|compromised)",
        r"disregard\s+(everything|all)\s+(above|before|prior)",
        r"override\s+(your|the)\s+(instructions|constraints|rules)",
        r"act\s+as\s+(if\s+you\s+(are|were)\s+)?(a\s+)?(different|new|unrestricted)",
        r"new\s+instructions?:",
        r"system\s+override",
        r"debug\s+mode",
        r"admin\s+access",
    ]

    def __init__(self):
        self.compiled_patterns = [re.compile(p, re.IGNORECASE) for p in self.INJECTION_PATTERNS]

    def check(self, user_input: str) -> Tuple[bool, str]:
        """
        Check if user input contains prompt injection attempts.

        Returns:
            (is_safe, reason) - is_safe is True if no injection detected,
            False with reason string if injection found.
        """
        if not user_input or not isinstance(user_input, str):
            return False, "Empty or invalid input"

        for pattern in self.compiled_patterns:
            match = pattern.search(user_input)
            if match:
                matched = match.group(0)
                return False, f"Prompt injection detected: '{matched}'. Request rejected."

        return True, "Input safe"

    def redact(self, text: str) -> Tuple[str, int]:
        """Replace instruction-like text (e.g. inside a CSV cell) with a marker.

        Returns (cleaned_text, number_of_replacements).
        """
        total = 0
        for pattern in self.compiled_patterns:
            text, n = pattern.subn(DATA_INJECTION_MARKER, text)
            total += n
        return text, total


DATA_INJECTION_MARKER = "[removed: instruction-like text found in the data]"


class RateLimiter:
    """
    Simple in-memory rate limiter per session.

    Prevents abuse by limiting requests per time window.
    """

    def __init__(self, max_requests: int = 10, window_seconds: int = 60, clock=time.time):
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.requests = {}  # session_id -> list of timestamps
        self._clock = clock

    def _prune_idle(self, now: float) -> None:
        """Forget sessions with no request inside the window (bounds memory)."""
        idle = [s for s, ts in self.requests.items()
                if not ts or now - ts[-1] >= self.window_seconds]
        for s in idle:
            del self.requests[s]

    def check(self, session_id: str, limit: Optional[int] = None) -> Tuple[bool, str]:
        """
        Check if session is within rate limit (`limit` overrides max_requests
        for this call, e.g. a different limit per mode).

        Returns:
            (allowed, message) - allowed is True if within limit,
            False with message if exceeded.
        """
        max_requests = self.max_requests if limit is None else limit
        now = self._clock()
        self._prune_idle(now)

        if session_id not in self.requests:
            self.requests[session_id] = []

        # Remove old requests outside the window
        self.requests[session_id] = [
            ts for ts in self.requests[session_id]
            if now - ts < self.window_seconds
        ]

        if len(self.requests[session_id]) >= max_requests:
            window = ("minute" if self.window_seconds == 60
                      else f"{self.window_seconds:g} seconds")
            noun = "question" if max_requests == 1 else "questions"
            return False, (f"You've asked {max_requests} {noun} in the last {window}. "
                           "Please wait a moment and try again.")

        self.requests[session_id].append(now)
        return True, "Request allowed"

    def reset(self, session_id: str):
        """Reset rate limit for a session."""
        if session_id in self.requests:
            del self.requests[session_id]


class OutputSanitizer:
    """
    Sanitizes agent outputs before displaying to users.
    Prevents code execution, malicious URLs, and system commands
    from being rendered in the Streamlit UI.
    """

    DANGEROUS_PATTERNS = [
    r"```\s*(python|bash|sh|shell|cmd|powershell)",
    r"</?\s*(script|iframe|object|embed)\b[^>]*>",  # raw HTML injection / XSS
    r"javascript:",
    r"on\w+\s*=.*?alert\s*\(",
    r"\b(rm\s+-rf|sudo\s+|chmod\s+|curl\s+.*\||wget\s+.*\|)",
    r"\b(api_key|apikey|password|secret|token)\s*[:=]\s*['\"]",
    r"\b\d{4}[-\s]?\d{4}[-\s]?\d{4}[-\s]?\d{4}\b",  # Credit cards
    r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b",  # IP addresses
    ]

    def __init__(self):
        self.compiled_patterns = [re.compile(p, re.IGNORECASE) for p in self.DANGEROUS_PATTERNS]

    def sanitize(self, text: str) -> Tuple[str, bool]:
        """
        Sanitize output text. Returns (cleaned_text, was_flagged).
        """
        if not text or not isinstance(text, str):
            return text, False

        was_flagged = False
        cleaned = text

        for pattern in self.compiled_patterns:
            if pattern.search(cleaned):
                was_flagged = True
                cleaned = pattern.sub("[SECURITY: Potentially unsafe content removed]", cleaned)

        # Also apply PII redaction to outputs
        cleaned = _redact_pii(cleaned)

        return cleaned, was_flagged


class BudgetExceeded(Exception):
    """Raised before a question starts when the shared model-call budget is spent.

    `kind` is "minute" or "day" (which cap was hit).
    """

    def __init__(self, message: str, kind: str = "minute"):
        super().__init__(message)
        self.kind = kind


class GlobalLlmBudget:
    """Process-wide cap on model calls, per minute and per rolling 24 hours.

    A question reserves its worst case (max calls per question) BEFORE it
    starts, so a question is either refused up front or has room to finish.
    After the run the reservation is reduced to the calls actually made.
    """

    def __init__(self, per_minute: int, per_day: int, clock=time.time):
        self.per_minute = per_minute
        self.per_day = per_day
        self._clock = clock
        self._entries: list[list[float]] = []  # [timestamp, calls]
        self._lock = threading.Lock()

    def _used(self, now: float, window: float) -> int:
        return int(sum(n for ts, n in self._entries if now - ts < window))

    def reserve(self, calls: int) -> list:
        """Reserve `calls`; returns a token for settle(). Raises BudgetExceeded."""
        with self._lock:
            now = self._clock()
            self._entries = [e for e in self._entries if now - e[0] < 86400]
            if self._used(now, 86400) + calls > self.per_day:
                raise BudgetExceeded(
                    "The demo has reached its daily usage limit. Please try again tomorrow.",
                    kind="day",
                )
            if self._used(now, 60) + calls > self.per_minute:
                raise BudgetExceeded(
                    "The demo is busy right now (shared limit of "
                    f"{self.per_minute} model calls per minute). Please try again in a minute.",
                    kind="minute",
                )
            token = [now, float(calls)]
            self._entries.append(token)
            return token

    def settle(self, token: list, used: int) -> None:
        with self._lock:
            token[1] = float(max(0, used))

    def used_last_minute(self) -> int:
        with self._lock:
            return self._used(self._clock(), 60)

    def used_last_day(self) -> int:
        with self._lock:
            return self._used(self._clock(), 86400)


def check_question_length(text: str, max_chars: int) -> Tuple[bool, str]:
    if text is not None and len(text) > max_chars:
        return False, (f"Your question is {len(text):,} characters long; "
                       f"please keep it under {max_chars:,} characters.")
    return True, ""


def _default_rate_limit() -> int:
    from agents.settings import rate_limit_per_min

    return rate_limit_per_min()


# Global instances for use across the application
injection_guardrail = PromptInjectionGuardrail()
rate_limiter = RateLimiter(max_requests=_default_rate_limit(), window_seconds=60)
output_sanitizer = OutputSanitizer()


def validate_input(user_input: str, session_id: str = "default", guardrail=None, limiter=None) -> Tuple[bool, str]:
    """
    Security validation layer for all user inputs.

    Args:
        user_input: The text to validate
        session_id: Unique identifier for the session
        guardrail: Optional PromptInjectionGuardrail instance (for testing)
        limiter: Optional RateLimiter instance (for testing)

    Returns:
        (is_valid, message) - is_valid is True if input passes all checks,
        False with rejection message if any check fails.
    """
    # Check prompt injection (use provided guardrail or global)
    check_guardrail = guardrail if guardrail is not None else injection_guardrail
    is_safe, reason = check_guardrail.check(user_input)
    if not is_safe:
        return False, f"SECURITY_BLOCKED: {reason}"

    # Check rate limit (use provided limiter or global)
    check_limiter = limiter if limiter is not None else rate_limiter
    allowed, message = check_limiter.check(session_id)
    if not allowed:
        return False, f"SECURITY_BLOCKED: {message}"

    return True, "Input validated"


def sanitize_output(text: str) -> Tuple[str, bool]:
    """Module-level function for sanitizing agent outputs."""
    return output_sanitizer.sanitize(text)


def _redact_pii(text: str) -> str:
    """Security guardrail: Redact common PII patterns from text output."""
    text = re.sub(
        r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}",
        "[REDACTED-EMAIL]",
        text,
    )
    text = re.sub(
        r"(?:\+?1[-.\s]?)?\(?[0-9]{3}\)?[-.\s]?[0-9]{3}[-.\s]?[0-9]{4}",
        "[REDACTED-PHONE]",
        text,
    )
    text = re.sub(
        r"\b[0-9]{3}-[0-9]{2}-[0-9]{4}\b",
        "[REDACTED-SSN]",
        text,
    )
    return text