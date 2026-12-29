from __future__ import annotations

import re


class SqlGuardError(ValueError):
    pass


_LABEL_RE = re.compile(r"^(?:sqlite|sqlquery|sql|query)\b\s*[:\-]?\s*", re.IGNORECASE)
_SELECT_RE = re.compile(r"(?:select|with)\b", re.IGNORECASE)
_QUOTED_RE = re.compile(r"'(?:[^']|'')*'" r'|"[^"]*"')
_DISALLOWED_RE = re.compile(
    r"\b(insert|update|delete|drop|alter|create|replace(?!\s*\()|truncate|attach|detach|pragma|vacuum|reindex|analyze|grant|revoke)\b",
    re.IGNORECASE,
)


def normalize_sql_response(raw_response: str) -> str:
    """The SQL without the markdown fence, label or prose a model may put around it."""
    for part in raw_response.split("```"):
        sql = _LABEL_RE.sub("", part.strip())
        if _SELECT_RE.match(sql):
            return sql
    return raw_response.strip()


def validate_select_sql(raw_response: str) -> str:
    sql = normalize_sql_response(raw_response)
    if not sql:
        raise SqlGuardError("Model did not return SQL.")

    # Quoted text is data: a payee or note may contain ";", "--" or "create".
    code = _QUOTED_RE.sub("''", sql)
    if "--" in code or "/*" in code or "*/" in code:
        raise SqlGuardError("SQL comments are not allowed.")

    if ";" in code.removesuffix(";"):
        raise SqlGuardError("Only one SQL statement is allowed.")

    if not _SELECT_RE.match(code):
        raise SqlGuardError("Only read-only SELECT queries are allowed.")

    if _DISALLOWED_RE.search(code):
        raise SqlGuardError("Read-only SELECT queries only.")

    return sql.removesuffix(";").strip()
