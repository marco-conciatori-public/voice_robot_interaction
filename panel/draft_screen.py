"""
The touch panel's drafting screen (mtg_cube_draft, docs/DESIGN.md section 7), shown in place of the eyes or the HUD
while the robot is in the autonomous mode's drafting sub-mode (panel_app.py draws it).

The mat on one side, as the Jetson's drafting sends it (its frames: the camera live while it guides the parking, then
the mat seen from above, warped to the A3 sheet's proportions, with the cards read outlined in green and those it
could not read in red), and a strip on the other, drawn here from the status: the drafting's state (while parking,
the one thing to do about it), the Look button ("look and choose", sent to the RDK X3, which forwards it to the
Jetson), the pick's name in large type, in the colour of its outline on the picture (mtg_cube_draft PLAN 2.5,
DESIGN 7), and one line on the last look; the cards' names are on the picture, once it is tapped. In landscape the
mat takes the screen's height at the sheet's proportions, so the picture fills it, and the strip the rest, about a
fifth; in portrait the mat is on top.

Only layout and words here, so they are tested without drawing.
"""

import math

import pygame

from robot_link import panel
from panel import ui

# the mat is an A3 sheet
MAT_ASPECT = math.sqrt(2)

LOOK_KEY = 'draft_look'
NEW_DRAFT_KEY = 'draft_new'
NEW_DRAFT_LABEL = 'NEW DRAFT'
UNDO_KEY = 'draft_undo'
UNDO_LABEL = 'UNDO'
# the picture itself toggles the card names on it; the X beside DRAFTING opens the app, and nothing else here does
NAMES_KEY = 'draft_names'
CLOSE_KEY = 'draft_close'
NAMES_HINT = 'Tap the picture for the names'
FEWER_PLAYERS_KEY = 'draft_fewer_players'
MORE_PLAYERS_KEY = 'draft_more_players'
# mtg_cube_draft's draft_state.MAX_PLAYERS, which the panel's program does not import; a test holds the two together
MAX_PLAYERS = 16
PICK_COLOUR = panel.PICK_COLOUR
WORK_BAR_PERIOD = 2.0  # seconds, there and back


def layout(area, mm) -> dict:
    """{'mat', 'strip'}: the mat's picture as large as it fits, the strip in what is left (at least 18 mm)."""
    gap = mm(1.2)
    minimum_strip = mm(18)
    if area.width >= area.height:
        mat_width = min(round(area.height * MAT_ASPECT), area.width - minimum_strip - gap)
        mat = pygame.Rect(area.left, area.top, mat_width, area.height)
        strip = pygame.Rect(mat.right + gap, area.top, area.right - mat.right - gap, area.height)
    else:
        mat_height = min(round(area.width / MAT_ASPECT), area.height - minimum_strip - gap)
        mat = pygame.Rect(area.left, area.top, area.width, mat_height)
        strip = pygame.Rect(area.left, mat.bottom + gap, area.width, area.bottom - mat.bottom - gap)
    return {'mat': mat, 'strip': strip}


def describe(draft, jetson_up: bool, command_link) -> tuple:
    """(state text, colour, whether a look can be asked for) for the strip.

    draft: the 'draft' key of the Jetson app status (robot_link/panel.py), None while the Jetson has not started
    drafting. command_link: the RDK X3's jetson_command_link, the line a look and the start of the drafting go on.
    """
    if not jetson_up:
        return 'Jetson app down', ui.RED, False
    if command_link is False:
        return 'no link to the Jetson', ui.RED, False
    if not isinstance(draft, dict):
        return 'waiting for the Jetson', ui.YELLOW, False
    state = draft.get('state')
    if state == panel.DRAFT_READY:
        return 'ready', ui.GREEN, True
    if state == panel.DRAFT_PARKING:
        # LOOK stays on: tapped while parking, it takes the robot as parked where it stands
        parking = draft.get('parking') if isinstance(draft.get('parking'), dict) else {}
        if parking.get('ok'):
            return 'parked well', ui.GREEN, True
        return parking.get('instruction') or 'parking: looking for the mat', ui.YELLOW, True
    if state == panel.DRAFT_STARTING:
        return 'starting: camera, focus, cards', ui.YELLOW, False
    if state == panel.DRAFT_LOOKING:
        return 'looking...', ui.YELLOW, False
    if state == panel.DRAFT_ERROR:
        return f'error: {draft.get("error") or "unknown"}', ui.RED, False
    return f'{state}', ui.YELLOW, False


def working(draft, jetson_up: bool, command_link) -> bool:
    """The robot is busy and the table has only to wait: starting (the focus alone takes some 12 s) or looking (8 to
    16 s). The panel then moves a bar on the grey Look button, since a still screen with its buttons grey looks stuck
    (Marco, 2026-12-21). Never on an old state, with the Jetson down or out of reach: nothing may be going on there."""
    return (bool(jetson_up) and command_link is not False and isinstance(draft, dict)
            and draft.get('state') in (panel.DRAFT_STARTING, panel.DRAFT_LOOKING))


def work_bar_lit(bar, now: float) -> pygame.Rect:
    """The lit part of the bar at now (time.monotonic()), a third of it going from end to end and back. It says that
    the robot works, not how far it is: a look takes twice as long as another, so a bar filling up would be a guess."""
    lit = pygame.Rect(bar.left, bar.top, bar.width // 3, bar.height)
    along = (1 - math.cos(2 * math.pi * (now % WORK_BAR_PERIOD) / WORK_BAR_PERIOD)) / 2  # slower at the ends
    lit.left += round(along * (bar.width - lit.width))
    return lit


def summary(draft) -> str:
    """One line on the last look, '' before the first. No names: the picture has them on its cards (spots)."""
    look = draft.get('last_look') if isinstance(draft, dict) else None
    if not isinstance(look, dict):
        return ''
    if not look.get('mat_found'):
        return f'mat not found · {look.get("seconds", 0):.1f} s'
    cards = look.get('cards') or []
    words = [f'{len(cards)} card{"" if len(cards) == 1 else "s"}']
    if look.get('unreadable'):
        words.append(f'{look["unreadable"]} unreadable')
    words.append(f'{look.get("seconds", 0):.1f} s')
    if draft.get('started') and 'players' in draft:
        # set before the first look and checked by every pack back since (mtg_cube_draft PLAN 3.3)
        count = draft.get('players')
        words.append(f'{count} player{"" if count == 1 else "s"}' if count else 'players not known')
    return ' · '.join(words)


def pick(draft):
    """(text, colour, large) for the strip's line on the pick, None when there is nothing to say.

    The pick's name, large: the primary signal (DESIGN 7). Or, when the last look saw the whole mat but could not read
    a card, why there is no pick, which the red outline on the picture shows. Only while ready: once another look is
    asked for the last pick is out of date, and while parking the instruction is what matters.
    """
    if not isinstance(draft, dict) or draft.get('state') != panel.DRAFT_READY:
        return None
    look = draft.get('last_look')
    if not isinstance(look, dict):
        if taken_back(draft):
            return 'Taken back', ui.YELLOW, False
        return ('Resumed', ui.GREEN, False) if resumed(draft) else None
    if look.get('doubt') and not look.get('confirmed'):
        # mtg_cube_draft PLAN 3.3: what does not add up, its cards outlined in red; the same look again goes on
        return look['doubt'], ui.RED, False
    if look.get('pick'):
        return look['pick'], PICK_COLOUR, True
    unreadable = look.get('unreadable') or 0
    if look.get('mat_whole') and unreadable:
        cards = 'the card' if unreadable == 1 else f'the {unreadable} cards'
        return f'No pick: cannot read {cards} in red', ui.RED, False
    return None


def note(draft):
    """A small line under the pick, None when there is nothing to add: the pick was taken out of this pack already
    (LOOK again before the pack went on), or the look is in doubt (what to do), or was and is placed since the same
    look came again. Only while ready, as the pick."""
    if not isinstance(draft, dict) or draft.get('state') != panel.DRAFT_READY:
        return None
    look = draft.get('last_look')
    if not isinstance(look, dict):
        if taken_back(draft):
            return 'Put the pack right, then LOOK.'
        going_on = resumed(draft)
        if going_on is None:
            return None
        # NEW DRAFT, right below, is the way out for a table that wanted a new draft
        return f'{going_on[2]} card{"" if going_on[2] == 1 else "s"} drafted.'
    if look.get('taken') and look.get('pick'):
        return 'Already taken out of this pack: pass it on.'
    if look.get('doubt'):
        return 'Checked at the table: going on.' if look.get('confirmed') else 'Check, then LOOK.'
    unreadable = look.get('unreadable') or 0
    if unreadable and look.get('pick'):
        # the second look in a row that could not read every card: the table looked again rather than fix it
        return f'Picked without the card{"" if unreadable == 1 else "s"} in red.'
    if unreadable and look.get('mat_whole'):
        # two lines in the landscape strip: 'skip' is what picking without it means
        return 'Fix it, or LOOK again to skip it.' if unreadable == 1 else 'Fix them, or LOOK again to skip them.'
    return None


def taken_back(draft):
    """(pack number, pick number) of the look the panel's UNDO took back last (mtg_cube_draft PLAN 3.4), until the
    next look; None otherwise. Named by its pack and pick, as the strip showed it: the table never sees look
    numbers."""
    back = draft.get('taken_back') if isinstance(draft, dict) else None
    if not isinstance(back, dict) or not back.get('pack_number') or not back.get('pick_number'):
        return None
    return back['pack_number'], back['pick_number']


def resumed(draft):
    """(pack number, pick number, cards drafted) of the draft kept on disk that entering went on with (mtg_cube_draft
    PLAN 3.5), where its last look stood, until the next look; None otherwise."""
    going_on = draft.get('resumed') if isinstance(draft, dict) else None
    if not isinstance(going_on, dict) or not going_on.get('pack_number') or not going_on.get('pick_number'):
        return None
    return going_on['pack_number'], going_on['pick_number'], int(going_on.get('drafted') or 0)


_SPOT_COLOURS = {'pick': PICK_COLOUR, 'doubted': ui.RED, 'unread': ui.RED}


def spots(draft) -> list:
    """(text, colour, x, y, width) for each card of the last look, to write on it in the picture: its name in the
    colour of its outline, '?' on one it could not read; x, y its centre and width its width across, as fractions of
    the picture. Only while ready after a look that saw the whole mat, when the picture is that look's; empty
    otherwise, or from a Jetson that does not say where the cards lie."""
    if not isinstance(draft, dict) or draft.get('state') != panel.DRAFT_READY:
        return []
    look = draft.get('last_look')
    if not isinstance(look, dict) or not look.get('mat_whole'):
        return []
    found = []
    for spot in look.get('spots') or []:
        try:
            x, y, width = float(spot['x']), float(spot['y']), float(spot['width'])
        except (KeyError, TypeError, ValueError):
            continue
        found.append((spot.get('name') or '?', _SPOT_COLOURS.get(spot.get('kind'), ui.FACE_TEXT), x, y, width))
    return found


def undoable(draft) -> bool:
    """Whether UNDO has a look to take back: one placed in this draft, from a Jetson that says so."""
    return isinstance(draft, dict) and draft.get('started') is True


def players(draft):
    """The players at the table, as the strip's - and + show them, while the draft can still be told: until its first
    look is placed (mtg_cube_draft PLAN 3.3), from a Jetson that says so. '?' while not known; None when not offered.
    After the first look a pack back at another number of picks puts it right, once the table has checked."""
    if not isinstance(draft, dict) or draft.get('started') is not False:
        return None
    if draft.get('state') not in (panel.DRAFT_READY, panel.DRAFT_PARKING):
        return None
    count = draft.get('players')
    return str(count) if count else '?'


def position(draft):
    """'Pack 1 · pick 3' for the pack on the mat (mtg_cube_draft PLAN 3.1), None when there is none to tell. Only while
    ready, as the pick: once another look is asked for, the pack on the mat may be the next one."""
    if not isinstance(draft, dict) or draft.get('state') != panel.DRAFT_READY:
        return None
    look = draft.get('last_look')
    if not isinstance(look, dict):
        back = taken_back(draft) or resumed(draft)  # the look UNDO took back, or the draft's last on entering
        return f'Pack {back[0]} · pick {back[1]}' if back else None
    if not look.get('pack_number') or not look.get('pick_number'):
        return None
    return f'Pack {look["pack_number"]} · pick {look["pick_number"]}'


def wrap_parts(font, parts, max_width: int, max_lines: int = 2) -> list:
    """parts joined by ' · ' on at most max_lines lines of max_width, broken only between two of them, so that '8
    players' stays whole; the last line cut if it must be."""
    lines = []
    for part in parts:
        if lines and (font.size(f'{lines[-1]} · {part}')[0] <= max_width or len(lines) == max_lines):
            lines[-1] = f'{lines[-1]} · {part}'
        else:
            lines.append(part)
    return [ui.fit_text(font, line, max_width) for line in lines]


def wrap_in_largest(choices, text: str, max_width: int) -> tuple:
    """(font, lines): text wrapped in the first of choices, (font, most lines) largest first, that holds it whole;
    else in the last, cut where it must be. A card's name can run to "Fable of the Mirror-Breaker // Reflection of
    Kiki-Jiki", which the large type in the landscape strip, about ten letters a line, cannot hold."""
    words = str(text).split()
    for font, max_lines in choices:
        lines = _wrapped_whole(font, words, max_width)
        if lines is not None and len(lines) <= max_lines:
            return font, lines
    return font, ui.wrap_text(font, text, max_width, max_lines=max_lines)


def holds_whole(choices, text: str, max_width: int) -> bool:
    """Whether one of choices, (font, most lines), holds text whole, as wrap_in_largest tries them."""
    words = str(text).split()
    return any((lines := _wrapped_whole(font, words, max_width)) is not None and len(lines) <= max_lines
               for font, max_lines in choices)


def _wrapped_whole(font, words: list, max_width: int):
    """words on as few lines of max_width as they go, each line as full as it can be (as ui.wrap_text breaks them),
    or None when a word alone is wider. Never cuts, so trying a font costs nothing on the screen."""
    lines = []
    for word in words:
        if font.size(word)[0] > max_width:
            return None
        if lines and font.size(f'{lines[-1]} {word}')[0] <= max_width:
            lines[-1] = f'{lines[-1]} {word}'
        else:
            lines.append(word)
    return lines
