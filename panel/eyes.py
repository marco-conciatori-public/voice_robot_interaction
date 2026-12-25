"""
The mantis eyes of the touch panel's face (panel_app.py: the eyes screen, the HUD's corner, the Eyes button).

Two big compound eyes, slanted like a praying mantis's, each with the dark "pseudopupil" a real mantis seems to
have: the spot that follows whoever looks at it. Here it follows the vision target, or glances around when
nothing is going on.

EyesAnimator is the motion (moods, blinks, glances, the pupils following a target): plain numbers advanced with
the time, tested without a screen. draw_eyes draws a pair of eyes in a rectangle, at any size, as polygons clipped
by the lids (no per-frame surfaces or rotations: the Jetson draws a frame in a few ms); EyeSprites keeps the glow
behind them, which only changes with their size. eyes_dirty says what changed between two frames, so only that is
rotated onto the display.

The shapes follow the design canvas "Mantis panel: fun ideas" (Eyes component): sizes in its units, an eye
box of 340 x 250 with a gap of 120 between the two eyes, slanted by 16 degrees.
"""

import math
import random
from functools import lru_cache
from dataclasses import dataclass, fields, replace

import pygame

EYE_WIDTH, EYE_HEIGHT, EYE_GAP = 340, 250, 120  # design units
SLANT = 16  # degrees, the outer corners up
GLOW = 40  # glow width, design units
# the CSS border radii of the left eye's box, as fractions of its width / height: top-left, top-right,
# bottom-right, bottom-left (the right eye is its mirror image)
_RADII_X = (0.62, 0.38, 0.55, 0.45)
_RADII_Y = (0.58, 0.58, 0.42, 0.42)


@dataclass(frozen=True)
class Look:
    """How an eye looks at one moment."""
    lid_top: float = 0.0     # fraction of the eye height hidden by the upper lid (straight)
    lid_bottom: float = 0.0  # height of the lower lid (curved: the crescent of a happy eye), fraction of the height
    pupil_x: float = 0.0     # pupil centre offset on the screen, fraction of the eye width, + = right
    pupil_y: float = 0.0     # fraction of the eye height, + = down
    pupil: float = 0.256     # pupil diameter, fraction of the eye height
    scale: float = 1.0       # size of the whole eye
    # the upper lid's edge: 0 = along the eye's slant (down towards the nose: a fierce look), 1 = level on the
    # screen (calm); below 0 fiercer, above 1 down towards the outer corners (sad). lid_top is its height at the
    # eye's middle.
    lid_tilt: float = 1.0

    def values(self) -> tuple:
        """The fields in order (dataclasses.astuple, without its deep copy: it runs a few times a frame)."""
        return (self.lid_top, self.lid_bottom, self.pupil_x, self.pupil_y, self.pupil, self.scale, self.lid_tilt)


assert [field.name for field in fields(Look)] == ['lid_top', 'lid_bottom', 'pupil_x', 'pupil_y', 'pupil', 'scale',
                                                   'lid_tilt']
MOODS = {
    'idle':      Look(0.12, 0.0, 0.0, 0.024, 0.256, 1.0, 1.0),
    'listening': Look(0.0, 0.0, 0.0, -0.016, 0.28, 1.06, 1.0),
    'thinking':  Look(0.06, 0.0, -0.2, -0.2, 0.24, 1.0, 1.0),
    'speaking':  Look(0.08, 0.0, 0.0, 0.0, 0.256, 1.0, 1.0),
    'tracking':  Look(0.12, 0.0, 0.0, 0.0, 0.256, 1.0, 0.0),
    'searching': Look(0.12, 0.0, 0.0, 0.0, 0.256, 1.0, 0.4),
    'happy':     Look(0.08, 0.30, 0.0, -0.05, 0.256, 1.0, 1.0),  # gentle: wide open over a high lower lid looks manic
    'surprised': Look(0.0, 0.0, 0.0, 0.0, 0.144, 1.12, 1.0),
    'sleepy':    Look(0.46, 0.0, 0.0, 0.16, 0.256, 0.96, 1.0),
    'offline':   Look(0.40, 0.0, 0.0, 0.12, 0.2, 0.96, 1.0),
    'asleep':    Look(0.97, 0.0, 0.0, 0.16, 0.256, 0.96, 0.0),  # closed: a sliver of the bottom of the eye
    # only as expressions chosen by the voice's model (panel.VOICE_EXPRESSIONS), like happy, surprised and sleepy
    'sad':       Look(0.30, 0.0, 0.0, 0.16, 0.28, 0.96, 2.6),
    'angry':     Look(0.32, 0.0, 0.0, 0.06, 0.2, 1.02, -0.6),
    'pensive':   Look(0.24, 0.0, 0.2, -0.12, 0.24, 1.0, 1.0),  # looks away on the other side than thinking
}
# seconds to get most of the way to a new look: the eyes close slowly when falling asleep, pop when surprised
_LOOK_TIME = {'asleep': 0.7, 'sleepy': 0.4, 'surprised': 0.05}
_LOOK_TIME_DEFAULT = 0.13
_GAZE_TIME = 0.06  # pupils jump from one point to the next, like a glance
_PURSUIT_TIME = 0.25  # but follow a target smoothly: its position arrives only twice a second
BLINK_TIME = 0.16  # seconds, eye fully open to fully open again
_GAZE_RANGE = (0.3, 0.25)  # pupil offset at the edge of the target's image, fractions of the eye size
_QUANTUM = 300  # look values are rounded to 1/_QUANTUM: changes smaller than about a pixel are not drawn again


class EyesAnimator:
    def __init__(self, now: float = 0.0, seed=None):
        self.random = random.Random(seed)
        self.mood = 'idle'
        self.look = MOODS['idle']
        self.squash = 1.0  # vertical size during a blink
        self.level = 0.0  # loudness, smoothed
        self.last_time = now
        self.blink_start = None
        self.next_blink = now + self._blink_interval()
        self.glance = (MOODS['idle'].pupil_x, MOODS['idle'].pupil_y)
        self.next_glance = now + self.random.uniform(1.5, 4.0)

    def _blink_interval(self) -> float:
        return self.random.uniform(2.5, 6.0) * (1.8 if self.mood == 'sleepy' else 1.0)

    def update(self, now: float, mood: str, gaze=None, level: float = 0.0) -> None:
        """Advance to now. gaze: (x, y) in -1..1 where the pupils look (the target), None for the mood's own;
        level: 0-1 loudness of the voice, which makes the pupils pulse (whatever the mood: an answer can be spoken
        with any expression); 0 outside listening and speaking."""
        dt = min(max(now - self.last_time, 0.0), 0.5)
        self.last_time = now
        if mood not in MOODS:
            mood = 'idle'
        self.mood = mood
        target = MOODS[mood]

        gaze_time = _GAZE_TIME
        if gaze is not None:
            pupil_x, pupil_y = gaze[0] * _GAZE_RANGE[0], gaze[1] * _GAZE_RANGE[1]
            gaze_time = _PURSUIT_TIME
        elif mood == 'searching':
            # looking left and right for the target
            pupil_x, pupil_y = 0.28 * math.sin(2 * math.pi * now / 3.5), 0.04
            gaze_time = _PURSUIT_TIME / 2
        elif mood == 'idle':
            if now >= self.next_glance:
                if self.random.random() < 0.45:
                    self.glance = (target.pupil_x, target.pupil_y)
                else:
                    self.glance = (self.random.uniform(-0.22, 0.22), self.random.uniform(-0.1, 0.12))
                self.next_glance = now + self.random.uniform(1.5, 5.0)
            pupil_x, pupil_y = self.glance
        else:
            pupil_x, pupil_y = target.pupil_x, target.pupil_y

        self.level += (level - self.level) * (1 - math.exp(-dt / 0.06)) if dt > 0 else 0.0
        pupil = target.pupil + 0.1 * self.level
        target = replace(target, pupil_x=pupil_x, pupil_y=pupil_y, pupil=pupil)

        look_step = 1 - math.exp(-dt / _LOOK_TIME.get(mood, _LOOK_TIME_DEFAULT)) if dt > 0 else 0.0
        gaze_step = 1 - math.exp(-dt / gaze_time) if dt > 0 else 0.0
        current = self.look.values()
        wanted = target.values()
        steps = (look_step, look_step, gaze_step, gaze_step, look_step, look_step, look_step)
        self.look = Look(*(value + (goal - value) * step for value, goal, step in zip(current, wanted, steps)))

        # blinking: not with the eyes (nearly) closed
        if self.blink_start is None and now >= self.next_blink:
            if self.look.lid_top < 0.8:
                self.blink_start = now
            else:
                self.next_blink = now + self._blink_interval()
        if self.blink_start is not None:
            phase = (now - self.blink_start) / BLINK_TIME
            if phase >= 1:
                self.blink_start = None
                self.squash = 1.0
                # now and then a double blink
                self.next_blink = now + (0.12 if self.random.random() < 0.2 else self._blink_interval())
            else:
                self.squash = 1 - 0.94 * (1 - abs(2 * phase - 1))

    def blink_now(self, now: float) -> None:
        self.next_blink = now

    def drawn_look(self) -> Look:
        """The look as drawn: rounded, so a change of less than about a pixel draws nothing new."""
        return Look(*(round(value * _QUANTUM) / _QUANTUM for value in self.look.values()))

    def signature(self) -> tuple:
        """Changes only when the eyes look different on the screen."""
        return tuple(round(value * _QUANTUM) for value in self.look.values()) + (round(self.squash, 2),)


# ---------------------------------------------------------------------- drawing

def _shape(width: float, height: float, mirrored: bool, points_per_corner: int = 14) -> list:
    """Outline of an eye in a width x height box: four quarter ellipses, as the CSS border radii draw it."""
    corners = []
    # (radius x, radius y, centre x, centre y, start angle) of each corner, clockwise from the top-left
    rx, ry = _RADII_X, _RADII_Y
    specs = [
        (rx[0], ry[0], rx[0], ry[0], 180),
        (rx[1], ry[1], 1 - rx[1], ry[1], 270),
        (rx[2], ry[2], 1 - rx[2], 1 - ry[2], 0),
        (rx[3], ry[3], rx[3], 1 - ry[3], 90),
    ]
    for radius_x, radius_y, centre_x, centre_y, start in specs:
        for index in range(points_per_corner):
            angle = math.radians(start + 90 * index / points_per_corner)
            corners.append((centre_x + radius_x * math.cos(angle), centre_y + radius_y * math.sin(angle)))
    if mirrored:
        corners = [(1 - x, y) for x, y in reversed(corners)]
    return [(x * width, y * height) for x, y in corners]


def _clip_half_plane(points: list, a: float, b: float, c: float) -> list:
    """The part of a polygon where a*x + b*y + c >= 0 (Sutherland-Hodgman, one edge)."""
    result = []
    for index, current in enumerate(points):
        previous = points[index - 1]
        current_value = a * current[0] + b * current[1] + c
        previous_value = a * previous[0] + b * previous[1] + c
        if (current_value >= 0) != (previous_value >= 0):
            share = previous_value / (previous_value - current_value)
            result.append((previous[0] + (current[0] - previous[0]) * share,
                           previous[1] + (current[1] - previous[1]) * share))
        if current_value >= 0:
            result.append(current)
    return result


def _clip_convex(points: list, clip: list) -> list:
    """The part of a polygon inside the convex polygon clip (either winding)."""
    area = sum(x0 * y1 - x1 * y0 for (x0, y0), (x1, y1) in zip(clip, clip[1:] + clip[:1]))
    sign = 1 if area > 0 else -1
    xs, ys = [x for x, _ in points], [y for _, y in points]
    corners = ((min(xs), min(ys)), (max(xs), min(ys)), (max(xs), max(ys)), (min(xs), max(ys)))
    for (x0, y0), (x1, y1) in zip(clip, clip[1:] + clip[:1]):
        if len(points) < 3:
            return []
        a, b = -(y1 - y0) * sign, (x1 - x0) * sign
        c = -(a * x0 + b * y0)
        # an edge the polygon's bounding box lies wholly inside of cuts nothing: most of them, for a pupil
        if all(a * x + b * y + c >= 0 for x, y in corners):
            continue
        points = _clip_half_plane(points, a, b, c)
    return points


def _ellipse(centre_x, centre_y, radius_x, radius_y, points: int = 36) -> list:
    return [(centre_x + radius_x * math.cos(2 * math.pi * index / points),
             centre_y + radius_y * math.sin(2 * math.pi * index / points)) for index in range(points)]


def _bounding_rect(points: list, grow: int = 2):
    if not points:
        return None
    xs, ys = [x for x, _ in points], [y for _, y in points]
    left, top = int(math.floor(min(xs))) - grow, int(math.floor(min(ys))) - grow
    return pygame.Rect(left, top, int(math.ceil(max(xs))) + grow - left, int(math.ceil(max(ys))) + grow - top)


class EyeSprites:
    """The glow behind a pair of eyes: the blurred light of each eye, made once for a size (~20 ms on the Jetson),
    and the background of the eyes' rectangle with both glows at a brightness (a few ms)."""

    def __init__(self, max_entries: int = 16):
        self.max_entries = max_entries
        self._lights = {}
        self._layers = {}

    def _cached(self, cache: dict, key, make):
        value = cache.get(key)
        if value is None:
            if len(cache) >= self.max_entries:
                cache.pop(next(iter(cache)))
            value = make()
            cache[key] = value
        return value

    def light(self, width: int, height: int, mirrored: bool, angle: float, margin: int, colour):
        """The glow of one eye at full brightness, slanted, on black (to be added to the background)."""
        def make():
            size = (width + 2 * margin, height + 2 * margin)
            light = pygame.Surface(size)
            light.fill((0, 0, 0))
            pygame.draw.polygon(light, colour, [(x + margin, y + margin) for x, y in _shape(width, height, mirrored)])
            # a cheap blur: down to an eighth and back up, twice
            for _ in range(2):
                small = pygame.transform.smoothscale(light, (max(1, size[0] // 8), max(1, size[1] // 8)))
                light = pygame.transform.smoothscale(small, size)
            light.fill((110, 110, 110), special_flags=pygame.BLEND_RGB_MULT)
            return pygame.transform.rotate(light, -angle)
        return self._cached(self._lights, (width, height, mirrored, angle, margin, tuple(colour)), make)

    def layer(self, size: tuple, eyes: list, margin: int, colour, background, brightness: float):
        """The eyes' rectangle: background and glows. eyes: (centre in the rectangle, width, height, mirrored,
        angle) of each eye."""
        def make():
            layer = pygame.Surface(size)
            layer.fill(background)
            if brightness > 0.02:
                for centre, width, height, mirrored, angle in eyes:
                    light = self.light(width, height, mirrored, angle, margin, colour)
                    if brightness < 0.99:
                        light = light.copy()
                        level = int(255 * brightness)
                        light.fill((level, level, level), special_flags=pygame.BLEND_RGB_MULT)
                    layer.blit(light, light.get_rect(center=centre), special_flags=pygame.BLEND_RGB_ADD)
            return layer
        key = (size, tuple(eyes), margin, tuple(colour), tuple(background), brightness)
        return self._cached(self._layers, key, make)


@lru_cache(maxsize=64)
def _shape_centred(width, height, mirrored) -> tuple:
    return tuple((x - width / 2, y - height / 2) for x, y in _shape(width, height, mirrored))


def _place(points: list, squash: float, angle: float, centre) -> list:
    """Eye-frame points (origin at the eye's centre) to the screen: squashed (blink), slanted, moved."""
    radians = math.radians(angle)
    cos, sin = math.cos(radians), math.sin(radians)
    return [(centre[0] + x * cos - y * squash * sin, centre[1] + x * sin + y * squash * cos) for x, y in points]


def fit_scale(rect, glow: bool) -> float:
    """Design units to pixels, so that the pair fits rect whatever the look (the largest eye, slanted, with
    its glow)."""
    rect = pygame.Rect(rect)
    largest = max(look.scale for look in MOODS.values()) * 1.02
    slant = math.radians(SLANT)
    # the slanted box's corners are empty (the eye is round), and the glow fades out: a little of it may be cut
    margin = GLOW * 0.6 if glow else 0
    eye_w = (EYE_WIDTH * math.cos(slant) + EYE_HEIGHT * math.sin(slant) * 0.5) * largest + 2 * margin
    eye_h = (EYE_WIDTH * math.sin(slant) * 0.5 + EYE_HEIGHT * math.cos(slant)) * largest + 2 * margin
    return max(0.01, min(rect.width / (EYE_WIDTH + EYE_GAP + eye_w), rect.height / eye_h))


def draw_eyes(surface, rect, look: Look, squash: float, colour, background, sprites: EyeSprites,
              glow: bool = True) -> dict:
    """Draw the pair of eyes centred in rect. With glow, the whole rect is painted (background and glow);
    without, only the eyes are drawn over what is there, and background is the colour of their lids and pupils.

    Returns what was drawn, for eyes_dirty: which rectangles changed from one frame to the next."""
    rect = pygame.Rect(rect)
    unit = fit_scale(rect, glow)
    scale = round(look.scale, 2)
    width = max(4, int(EYE_WIDTH * unit * scale))
    height = max(3, int(EYE_HEIGHT * unit * scale))
    margin = int(GLOW * unit)
    # the glow goes out as the eyes close
    brightness = round(max(0.0, min(1.0, (0.95 - look.lid_top) / 0.45)), 1) if glow else 0.0
    # the glow is made for sizes a few percent apart: made again at every step of a change of size, it would
    # stutter (the eye's own outline is cut out of it at every frame, so it fits whatever the size)
    glow_scale = round(look.scale / 0.04) * 0.04
    glow_size = (max(4, int(EYE_WIDTH * unit * glow_scale)), max(3, int(EYE_HEIGHT * unit * glow_scale)))
    eyes = []
    for side in (-1, 1):
        angle = SLANT if side < 0 else -SLANT  # clockwise on the screen for the left eye
        centre = (round(rect.centerx + side * (EYE_WIDTH + EYE_GAP) / 2 * unit), rect.centery)
        eyes.append((centre, width, height, side > 0, angle))
    layer_key = None
    previous_clip = surface.get_clip()
    surface.set_clip(rect if previous_clip is None else rect.clip(previous_clip))
    if glow:
        local = tuple(((centre[0] - rect.left, centre[1] - rect.top), glow_size[0], glow_size[1], mirrored, angle)
                      for centre, _, _, mirrored, angle in eyes)
        surface.blit(sprites.layer(rect.size, local, margin, colour, background, brightness), rect)
        layer_key = (rect.size, local, brightness, tuple(colour))
    drawn = {'layer': layer_key, 'shape': (width, height, look.lid_top, look.lid_bottom, look.lid_tilt, squash),
             'eyes': [], 'pupils': []}
    for centre, w, h, mirrored, angle in eyes:
        radians = math.radians(angle)
        outline = list(_shape_centred(w, h, mirrored))
        visible = outline
        if look.lid_top > 0.002:
            # the lid's edge through its height at the eye's middle, turned against the eye's slant by lid_tilt
            # (level on the screen at 1); the eye shows below it
            slope = -math.tan(radians) * look.lid_tilt
            visible = _clip_half_plane(outline, -slope, 1.0, -(-h / 2 + look.lid_top * h))
        # the pupil, its screen offset turned into the eye's slanted frame
        offset_x, offset_y = look.pupil_x * w, look.pupil_y * h
        pupil_x = offset_x * math.cos(radians) + offset_y * math.sin(radians)
        pupil_y = -offset_x * math.sin(radians) + offset_y * math.cos(radians)
        radius = max(1.0, look.pupil * h / 2)
        pupil = _clip_convex(_ellipse(pupil_x, pupil_y, radius, radius, 28), visible) if len(visible) >= 3 else []
        lower = []
        if look.lid_bottom > 0.002 and len(visible) >= 3:
            # the lower lid: the top of an ellipse wider than the eye, over the eye's width only (the rest is
            # outside it, and cheaper not to clip)
            lid = look.lid_bottom * h
            arc = [(0.7 * w * math.cos(math.pi * (1 + index / 24)), h / 2 + lid * math.sin(math.pi * (1 + index / 24)))
                   for index in range(25)]
            arc = [(x, y) for x, y in arc if abs(x) <= w / 2 + 2]
            lower = _clip_convex(arc + [(w / 2 + 2, h / 2 + 2), (-w / 2 - 2, h / 2 + 2)], visible)
        if glow:
            # the glow does not show inside the eye: where the lids are, the background does
            pygame.draw.polygon(surface, background, _place(outline, 1.0, angle, centre))
        if len(visible) >= 3:
            pygame.draw.polygon(surface, colour, _place(visible, squash, angle, centre))
        for part in (lower, pupil):
            if len(part) >= 3:
                pygame.draw.polygon(surface, background, _place(part, squash, angle, centre))
        drawn['eyes'].append(_bounding_rect(_place(outline, squash, angle, centre)))
        drawn['pupils'].append(_bounding_rect(_place(pupil, squash, angle, centre)) if pupil else None)
    surface.set_clip(previous_clip)
    return drawn


def eyes_dirty(previous: dict, current: dict, rect) -> list:
    """The rectangles that differ between two frames of draw_eyes: all of rect when the glow changed, the eyes
    when their shape did (lids, blink, size), only the pupils when they just looked elsewhere."""
    rect = pygame.Rect(rect)
    if previous is None or previous['layer'] != current['layer']:
        return [rect]
    if previous['shape'] != current['shape']:
        pairs = zip(previous['eyes'], current['eyes'])
    else:
        pairs = zip(previous['pupils'], current['pupils'])
    dirty = []
    for before, after in pairs:
        parts = [part for part in (before, after) if part is not None]
        # also when the rectangle is the same: the lids move inside an eye that stays where it is
        if parts:
            dirty.append(parts[0].unionall(parts[1:]).clip(rect))
    return [part for part in dirty if part.width > 0 and part.height > 0]
