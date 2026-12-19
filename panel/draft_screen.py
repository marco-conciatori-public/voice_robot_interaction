"""
The touch panel's drafting screen (mtg_cube_draft, docs/DESIGN.md section 7), shown in place of the eyes or the HUD
while the robot is in the autonomous mode's drafting sub-mode (panel_app.py draws it).

The mat on one side, as the Jetson's drafting sends it (its frames: the camera live while it guides the parking, then
the mat seen from above, warped to the A3 sheet's proportions, with the cards read outlined in green and those it
could not read in red), and a strip on the other, drawn here from the status: the drafting's state (while parking,
the one thing to do about it), the Look button ("look and choose", sent to the RDK X3, which forwards it to the
Jetson), and what the last look read, in the picture's reading order; the pick's name joins it in phase 2. In
landscape the mat takes the screen's height at the sheet's proportions, so the picture fills it, and the strip the
rest, about a fifth; in portrait the mat is on top.

Only layout and words here, so they are tested without drawing.
"""

import math

import pygame

from robot_link import panel
from panel import ui

# the mat is an A3 sheet
MAT_ASPECT = math.sqrt(2)

LOOK_KEY = 'draft_look'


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


def summary(draft) -> tuple:
    """(one line on the last look, the names it read), ('', []) before the first."""
    look = draft.get('last_look') if isinstance(draft, dict) else None
    if not isinstance(look, dict):
        return '', []
    if not look.get('mat_found'):
        return f'mat not found · {look.get("seconds", 0):.1f} s', []
    cards = list(look.get('cards') or [])
    words = [f'{len(cards)} card{"" if len(cards) == 1 else "s"}']
    if look.get('unreadable'):
        words.append(f'{look["unreadable"]} unreadable')
    words.append(f'{look.get("seconds", 0):.1f} s')
    return ' · '.join(words), cards
