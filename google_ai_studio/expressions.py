"""
The expression tag of a model's reply: "[happy] Done, the arm is up." makes the touch panel's eyes happy while the
robot says "Done, the arm is up.", and "[sad]" alone is an answer made of the eyes only.

The prompt (configs/service_interface.yaml) teaches the model the tags; robot_link.panel.VOICE_EXPRESSIONS are the
names. No tag, or one that is not in the list, leaves the eyes to the voice's state (speaking, idle).
"""

import re

from robot_link.panel import VOICE_EXPRESSIONS

_KNOWN = re.compile(r'\[\s*(' + '|'.join(VOICE_EXPRESSIONS) + r')\s*\]\s*', re.IGNORECASE)
_UNKNOWN_AT_START = re.compile(r'^(\s*\[[A-Za-z][A-Za-z _-]*\])+')


def split_expression(text: str) -> tuple:
    """
    (expression, spoken text) of a reply, each None if there is none.

    The prompt asks for one tag at the start, but every known tag is taken out wherever it is, and so is an
    unknown one at the start: what stays in the text is read aloud. The first known one is the expression.
    """
    if not text:
        return None, None
    found = _KNOWN.search(text)
    expression = found.group(1).lower() if found else None
    spoken = _UNKNOWN_AT_START.sub('', _KNOWN.sub('', text)).strip()
    return expression, spoken or None
