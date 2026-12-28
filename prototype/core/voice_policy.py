"""Server-side safety boundary for automatically submitted transcriptions."""
import re

from core.intent import route_intent

# Unknown/risky action language gets reviewed even if the current router
# doesn't recognise the specific syntax. This is deliberately conservative.
_ACTION = re.compile(r"\b(?:remind|remember|forget|research|schedule|approve|reject|"
                     r"delete|cancel|execute|run|send|verify|search|look up|"
                     r"find out|check online|set up|change|save|store|reset|"
                     r"permission|enable|disable)\b", re.I)


def requires_confirmation(text: str) -> bool:
    intent = route_intent(text)
    if intent is not None:
        return intent.tool != "clock"
    return bool(_ACTION.search(text)) or text.lstrip().startswith("/")
