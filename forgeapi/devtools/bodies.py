"""The request body as the dashboard shows it."""
import json
from typing import Any
from urllib.parse import parse_qsl

MAX_TEXT = 2000


def parse_body(body: bytes, content_type: str) -> Any:
    """Parsed JSON or form data, otherwise the text cut to ``MAX_TEXT`` characters.  Nothing is hidden: dev only."""
    if not body:
        return None
    kind = content_type.split(";", 1)[0].strip().lower()
    try:
        if kind == "application/json" or kind.endswith("+json"):
            return json.loads(body)
        if kind == "application/x-www-form-urlencoded":
            return dict(parse_qsl(body.decode("utf-8", errors="replace"), keep_blank_values=True))
    except ValueError:
        pass
    return body.decode("utf-8", errors="replace")[:MAX_TEXT]


def clip(value: Any, limit: int = 4000) -> Any:
    """*value* as it is, or its JSON cut to *limit* characters when that is longer."""
    text = json.dumps(value, default=str)
    return value if len(text) <= limit else text[:limit] + "..."
