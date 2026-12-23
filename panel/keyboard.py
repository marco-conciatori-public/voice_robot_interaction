"""
The touch panel's on-screen keyboard, for the Wi-Fi page's network name and password: what has been typed, and
where its keys go. panel_app.py draws each key as a button.

Every printable ASCII character can be typed, all a Wi-Fi password may hold: the digits, the letters (with shift)
and the most common symbols on the first page, the 32 symbols on the second (#+=). Shift is one tap for the next
letter, a second tap for caps lock, a third turns it off.
"""

import pygame

SHIFT = 'shift'
DELETE = 'delete'
PAGE = 'page'
SPACE = ' '
SPECIAL = (SHIFT, DELETE, PAGE)

LETTERS = 'letters'
SYMBOLS = 'symbols'

SHIFT_OFF, SHIFT_ONCE, SHIFT_LOCK = 0, 1, 2
SHIFT_LABELS = {SHIFT_OFF: 'Shift', SHIFT_ONCE: 'SHIFT', SHIFT_LOCK: 'CAPS'}

ROW_UNITS = 10  # the widest row, in key widths


def _keys(characters: str) -> list:
    return [(character, 1) for character in characters]


# rows of (key, width in key widths); a key is the character it types or one of SPECIAL
_PAGES = {
    LETTERS: [
        _keys('1234567890'),
        _keys('qwertyuiop'),
        _keys('asdfghjkl'),
        [(SHIFT, 1.5)] + _keys('zxcvbnm') + [(DELETE, 1.5)],
        [(PAGE, 2), ('@', 1), ('.', 1), (SPACE, 4), ('-', 1), ('_', 1)],
    ],
    SYMBOLS: [
        _keys('1234567890'),
        _keys('!@#$%^&*()'),
        _keys('-_=+[]{}\\|'),
        _keys(';:\'",.<>') + [(DELETE, 2)],
        [(PAGE, 2), ('`', 1), ('~', 1), (SPACE, 4), ('/', 1), ('?', 1)],
    ],
}


class Keyboard:
    def __init__(self, text: str = '', max_length: int = 64):
        self.text = text
        self.max_length = max_length
        self.page = LETTERS
        self.shift = SHIFT_OFF

    def rows(self) -> list:
        """The current page: rows of (key, label, width in key widths)."""
        rows = []
        for row in _PAGES[self.page]:
            rows.append([(key, self.label(key), width) for key, width in row])
        return rows

    def label(self, key: str) -> str:
        if key == SHIFT:
            return SHIFT_LABELS[self.shift]
        if key == DELETE:
            return 'Del'
        if key == PAGE:
            return '#+=' if self.page == LETTERS else 'abc'
        if key == SPACE:
            return 'space'
        return key.upper() if self.shift and key.isalpha() else key

    def press(self, key: str) -> None:
        if key == SHIFT:
            self.shift = (self.shift + 1) % 3
        elif key == DELETE:
            self.text = self.text[:-1]
        elif key == PAGE:
            self.page = SYMBOLS if self.page == LETTERS else LETTERS
        elif len(self.text) < self.max_length:
            self.text += self.label(key) if key != SPACE else SPACE
            if self.shift == SHIFT_ONCE and key.isalpha():
                self.shift = SHIFT_OFF


def layout(rows: list, area, gap: int) -> list:
    """(key, label, rect) of every key of rows (Keyboard.rows()) in area: rows of equal height, a key ROW_UNITS
    times narrower than the area, a shorter row centred."""
    area = pygame.Rect(area)
    unit = (area.width - gap * (ROW_UNITS - 1)) / ROW_UNITS
    height = (area.height - gap * (len(rows) - 1)) / len(rows)
    placed = []
    for index, row in enumerate(rows):
        units = sum(width for _, _, width in row)
        x = area.left + (area.width - (units * unit + (units - 1) * gap)) / 2
        y = area.top + index * (height + gap)
        for key, label, width in row:
            span = width * unit + (width - 1) * gap
            placed.append((key, label, pygame.Rect(round(x), round(y), round(span), round(height))))
            x += span + gap
    return placed
