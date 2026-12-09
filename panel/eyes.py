"""
The mantis eyes of the touch panel's face (panel_app.py: the eyes screen, the HUD's corner, the Eyes button).

Two big compound eyes, slanted like a praying mantis's, each with the dark "pseudopupil" a real mantis seems to
have: the spot that follows whoever looks at it. Here it follows the vision target, or glances around when
nothing is going on.

EyesAnimator is the motion (moods, blinks, glances, the pupils following a target): plain numbers advanced with
the time, tested without a screen. draw_eyes draws a pair of eyes in a rectangle, at any size, with an EyeSprites
cache for what only depends on the size (the glow, the shape's mask).

The shapes follow the design canvas "Mantis panel: fun ideas" (Eyes component): sizes in its units, an eye
box of 340 x 250 with a gap of 120 between the two eyes, slanted by 16 degrees.
"""

import math
import random
from dataclasses import dataclass, astuple, replace

import pygame

EYE_WIDTH, EYE_HEIGHT, EYE_GAP = 340, 250, 120  # design units
SLANT = 16  # degrees, the outer corners up
GLOW = 40  # glow width, design units
# the CSS border radii of the left eye's box, as fractions of its width / height: top-left, top-right,
# bottom-right, bottom-left (the right eye is its mirror image)
_RADII_X = (0.62, 0.38, 0.55, 0.45)
_RADII_Y = (0.58, 0.58, 0.42, 0.42)
_KEY = (255, 0, 255)  # transparent colour of the intermediate layers; never an eye or background colour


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
    # screen (calm). lid_top is its height at the eye's middle.
    lid_tilt: float = 1.0


MOODS = {
    'idle':      Look(0.12, 0.0, 0.0, 0.024, 0.256, 1.0, 1.0),
    'listening': Look(0.0, 0.0, 0.0, -0.016, 0.28, 1.06, 1.0),
    'thinking':  Look(0.06, 0.0, -0.2, -0.2, 0.24, 1.0, 1.0),
    'speaking':  Look(0.08, 0.0, 0.0, 0.0, 0.256, 1.0, 1.0),
    'tracking':  Look(0.12, 0.0, 0.0, 0.0, 0.256, 1.0, 0.0),
    'searching': Look(0.12, 0.0, 0.0, 0.0, 0.256, 1.0, 0.4),
    'happy':     Look(0.0, 0.48, 0.0, -0.16, 0.256, 1.0, 1.0),
    'surprised': Look(0.0, 0.0, 0.0, 0.0, 0.144, 1.12, 1.0),
    'sleepy':    Look(0.46, 0.0, 0.0, 0.16, 0.256, 0.96, 1.0),
    'offline':   Look(0.40, 0.0, 0.0, 0.12, 0.2, 0.96, 1.0),
    'asleep':    Look(0.97, 0.0, 0.0, 0.16, 0.256, 0.96, 0.0),  # closed: a sliver of the bottom of the eye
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
        level: 0-1 loudness of the voice, which makes the pupils pulse while listening or speaking."""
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
        pupil = target.pupil + (0.1 * self.level if mood in ('listening', 'speaking') else 0.0)
        target = replace(target, pupil_x=pupil_x, pupil_y=pupil_y, pupil=pupil)

        look_step = 1 - math.exp(-dt / _LOOK_TIME.get(mood, _LOOK_TIME_DEFAULT)) if dt > 0 else 0.0
        gaze_step = 1 - math.exp(-dt / gaze_time) if dt > 0 else 0.0
        current = astuple(self.look)
        wanted = astuple(target)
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
        return Look(*(round(value * _QUANTUM) / _QUANTUM for value in astuple(self.look)))

    def signature(self) -> tuple:
        """Changes only when the eyes look different on the screen."""
        return astuple(self.drawn_look()) + (round(self.squash, 2),)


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


class EyeSprites:
    """What depends only on an eye's size and colours, made once: the glow around the shape (with the shape
    itself cut out of it) and a mask that paints over everything outside the shape."""

    def __init__(self, max_entries: int = 32):
        self.max_entries = max_entries
        self._cache = {}

    def get(self, width: int, height: int, margin: int, mirrored: bool, colour, background, glow: bool):
        key = (width, height, margin, mirrored, tuple(colour), tuple(background), glow)
        sprites = self._cache.get(key)
        if sprites is None:
            if len(self._cache) >= self.max_entries:
                self._cache.pop(next(iter(self._cache)))
            sprites = self._make(width, height, margin, mirrored, colour, background, glow)
            self._cache[key] = sprites
        return sprites

    @staticmethod
    def _make(width, height, margin, mirrored, colour, background, glow):
        size = (width + 2 * margin, height + 2 * margin)
        outline = [(x + margin, y + margin) for x, y in _shape(width, height, mirrored)]
        base = pygame.Surface(size)
        base.fill(background)
        light = None
        if glow and margin > 2:
            light = pygame.Surface(size)
            light.fill((0, 0, 0))
            pygame.draw.polygon(light, colour, outline)
            # a cheap blur: down to an eighth and back up, twice
            for _ in range(2):
                small = pygame.transform.smoothscale(light, (max(1, size[0] // 8), max(1, size[1] // 8)))
                light = pygame.transform.smoothscale(small, size)
            light.fill((110, 110, 110), special_flags=pygame.BLEND_RGB_MULT)
            base.blit(light, (0, 0), special_flags=pygame.BLEND_RGB_ADD)
        pygame.draw.polygon(base, background, outline)  # no glow inside the eye: lids show the background there
        mask = pygame.Surface(size)
        mask.fill(_KEY)
        pygame.draw.polygon(mask, (0, 0, 0), outline)
        mask.set_colorkey((0, 0, 0))
        return {'base': base, 'mask': mask, 'light': light, 'outline': outline}

    @staticmethod
    def dimmed_base(sprites: dict, background, brightness: float):
        """The glow at brightness 0-1, for eyes that are closing: a closed eye does not glow."""
        base = pygame.Surface(sprites['base'].get_size())
        base.fill(background)
        if sprites['light'] is not None and brightness > 0.02:
            light = sprites['light'].copy()
            level = int(255 * brightness)
            light.fill((level, level, level), special_flags=pygame.BLEND_RGB_MULT)
            base.blit(light, (0, 0), special_flags=pygame.BLEND_RGB_ADD)
            pygame.draw.polygon(base, background, sprites['outline'])
        return base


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
              glow: bool = True) -> pygame.Rect:
    """Draw the pair of eyes centred in rect (on a background of colour background). Returns the area drawn."""
    rect = pygame.Rect(rect)
    unit = fit_scale(rect, glow)
    scale = round(look.scale, 2)
    width = max(4, int(EYE_WIDTH * unit * scale))
    height = max(3, int(EYE_HEIGHT * unit * scale))
    margin = int(GLOW * unit) if glow else 2
    dirty = None
    previous_clip = surface.get_clip()
    surface.set_clip(rect if previous_clip is None else rect.clip(previous_clip))
    # the glow goes out as the eyes close
    brightness = max(0.0, min(1.0, (0.95 - look.lid_top) / 0.45))
    for side in (-1, 1):
        mirrored = side > 0
        angle = SLANT if side < 0 else -SLANT  # clockwise on the screen for the left eye
        cached = sprites.get(width, height, margin, mirrored, colour, background, glow)
        base, mask = cached['base'], cached['mask']
        if brightness < 1 and glow:
            base = EyeSprites.dimmed_base(cached, background, brightness)
        layer = pygame.Surface(base.get_size())
        layer.fill(colour)
        # the pupil, its screen offset turned into the eye's slanted frame
        offset_x, offset_y = look.pupil_x * width, look.pupil_y * height
        radians = math.radians(angle)
        local_x = offset_x * math.cos(radians) + offset_y * math.sin(radians)
        local_y = -offset_x * math.sin(radians) + offset_y * math.cos(radians)
        pygame.draw.circle(layer, background, (margin + width / 2 + local_x, margin + height / 2 + local_y),
                           max(1, look.pupil * height / 2))
        if look.lid_top > 0.002:
            # the lid's edge through its height at the eye's middle; turned against the eye's slant by lid_tilt,
            # so that at 1 it is level once the eye is slanted
            slope = -math.tan(radians) * look.lid_tilt
            middle_x, middle_y = margin + width / 2, margin + look.lid_top * height
            right = layer.get_width()
            pygame.draw.polygon(layer, _KEY, [(0, 0), (right, 0), (right, middle_y + slope * (right - middle_x)),
                                              (0, middle_y - slope * middle_x)])
        if look.lid_bottom > 0:
            lid = look.lid_bottom * height
            pygame.draw.ellipse(layer, _KEY, (margin - 0.2 * width, margin + height - lid, 1.4 * width, 2 * lid))
        layer.blit(mask, (0, 0))
        layer.set_colorkey(_KEY)
        eye = base.copy()
        eye.blit(layer, (0, 0))
        if squash < 0.999:
            squashed = pygame.Surface(eye.get_size())
            squashed.fill(background)
            short = pygame.transform.scale(eye, (eye.get_width(), max(1, int(eye.get_height() * squash))))
            squashed.blit(short, short.get_rect(center=squashed.get_rect().center))
            eye = squashed
        eye.set_colorkey(background)  # rotate pads the corners with it
        eye = pygame.transform.rotate(eye, -angle)
        eye.set_colorkey(background)
        centre = (rect.centerx + side * (EYE_WIDTH + EYE_GAP) / 2 * unit, rect.centery)
        placed = eye.get_rect(center=(round(centre[0]), round(centre[1])))
        surface.blit(eye, placed)
        dirty = placed if dirty is None else dirty.union(placed)
    surface.set_clip(previous_clip)
    return dirty.clip(rect)
