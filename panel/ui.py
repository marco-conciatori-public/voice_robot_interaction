"""
Drawing helpers of the touch panel: sizes in millimetres, screen rotation, colours, text and buttons.

Rotation is done here, not by X/xrandr: everything is drawn on a "logical" surface the way the screen is mounted,
then rotated onto the real display, and touch positions are mapped back the same way. So the screen can be
mounted in any orientation by changing one config value (or turned by 180 degrees with the Controls page's Rotate
screen), with or without an X server, and touch needs no calibration matrix.
"""

import pygame

ROTATIONS = (0, 90, 180, 270)  # clockwise, degrees

# colours (R, G, B)
BACKGROUND = (16, 18, 22)
PANEL = (32, 36, 44)
PANEL_PRESSED = (60, 66, 80)
TEXT = (230, 232, 236)
TEXT_DIM = (140, 146, 158)
GREEN = (46, 160, 67)
YELLOW = (210, 160, 30)
RED = (200, 50, 50)
GREY = (90, 94, 104)
BLUE = (40, 110, 200)
STOP_RED = (210, 30, 30)

STATE_COLOURS = {'ok': GREEN, 'warning': YELLOW, 'error': RED, 'stopped': GREY}

# the face and the HUD (panel/eyes.py, panel/hud.py)
FACE_BACKGROUND = (5, 8, 10)
ACCENT = (124, 255, 107)  # the eyes' green
AMBER = (255, 181, 71)
FACE_TEXT = (232, 245, 230)
FACE_DIM = (111, 135, 128)


class Geometry:
    """Converts millimetres on the real screen to pixels of the logical surface."""

    def __init__(self, px_per_mm: float):
        self.px_per_mm = px_per_mm

    def mm(self, millimetres: float) -> int:
        return int(round(millimetres * self.px_per_mm))


# ---------------------------------------------------------------------- rotation

def logical_size(screen_size: tuple, rotation: int) -> tuple:
    """Size of the logical surface (as mounted) for a display of native size screen_size."""
    width, height = screen_size
    return (height, width) if rotation in (90, 270) else (width, height)


def present(logical_surface, rotation: int):
    """The logical surface rotated clockwise by rotation, ready to show on the native display."""
    if rotation == 0:
        return logical_surface
    # pygame rotates counter-clockwise for positive angles
    return pygame.transform.rotate(logical_surface, -rotation)


def native_rect(rect, logical: tuple, rotation: int):
    """Where a rectangle of the logical surface ends up on the native display (see present())."""
    x, y, width, height = pygame.Rect(rect)
    logical_width, logical_height = logical
    if rotation == 0:
        return pygame.Rect(x, y, width, height)
    if rotation == 90:
        return pygame.Rect(logical_height - y - height, x, height, width)
    if rotation == 180:
        return pygame.Rect(logical_width - x - width, logical_height - y - height, width, height)
    if rotation == 270:
        return pygame.Rect(y, logical_width - x - width, height, width)
    raise ValueError(f'rotation must be one of {ROTATIONS}, got {rotation}')


def present_area(window, logical_surface, rect, rotation: int):
    """Copy one rectangle of the logical surface onto the native window, rotated: rotating only what changed
    costs a fraction of the whole screen (a full 1280 x 720 rotation takes ~9 ms on the Jetson). Returns the
    window rectangle to pass to pygame.display.update."""
    rect = pygame.Rect(rect).clip(logical_surface.get_rect())
    if rect.width <= 0 or rect.height <= 0:
        return None
    image = present(logical_surface.subsurface(rect), rotation)
    target = native_rect(rect, logical_surface.get_size(), rotation)
    window.blit(image, target.topleft)
    return target


def to_logical(point: tuple, logical: tuple, rotation: int) -> tuple:
    """Map a point of the native display back to the logical surface (inverse of present())."""
    x, y = point
    width, height = logical
    if rotation == 0:
        return x, y
    if rotation == 90:   # logical (lx, ly) is shown at native (height - 1 - ly, lx)
        return y, height - 1 - x
    if rotation == 180:
        return width - 1 - x, height - 1 - y
    if rotation == 270:  # logical (lx, ly) is shown at native (ly, width - 1 - lx)
        return width - 1 - y, x
    raise ValueError(f'rotation must be one of {ROTATIONS}, got {rotation}')


# ---------------------------------------------------------------------- text

def fit_text(font, text: str, max_width: int) -> str:
    """text, shortened with '...' until it fits max_width pixels."""
    if font.size(text)[0] <= max_width:
        return text
    while text and font.size(text + '...')[0] > max_width:
        text = text[:-1]
    return text + '...'


def fit_text_tail(font, text: str, max_width: int) -> str:
    """text, its start replaced by '...' until it fits max_width pixels: the end of what is being typed."""
    if font.size(text)[0] <= max_width:
        return text
    while text and font.size('...' + text)[0] > max_width:
        text = text[1:]
    return '...' + text


def wrap_text(font, text: str, max_width: int, max_lines: int = 2) -> list:
    """text split into at most max_lines lines that fit max_width, breaking after a space or '_'
    ('yolo11s_640_480_edgetpu' -> ['yolo11s_640_480_', 'edgetpu']); the last line is cut if still too long."""
    text = str(text)
    lines = []
    while len(lines) < max_lines - 1 and font.size(text)[0] > max_width:
        cut = None
        for index, character in enumerate(text):
            if character in ' _' and font.size(text[:index + 1].rstrip())[0] <= max_width:
                cut = index + 1
        if cut is None:
            break
        lines.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    lines.append(fit_text(font, text, max_width))
    return lines


def split_in_two(font, text: str) -> list:
    """text on two lines of about the same width, broken after a space or '_'
    ('yolov8s_640x480_bernoulli2_nv12' -> ['yolov8s_640x480_', 'bernoulli2_nv12']); one line if it cannot break."""
    text = str(text)
    best = None
    for index, character in enumerate(text[:-1]):
        if character in ' _':
            lines = [text[:index + 1].rstrip(), text[index + 1:].lstrip()]
            widest = max(font.size(line)[0] for line in lines)
            if best is None or widest < best[0]:
                best = (widest, lines)
    return [text] if best is None else best[1]


def draw_text(surface, font, text: str, colour, position: tuple, align: str = 'left', max_width: int = None):
    """Draw one line of text. position is the left / centre / right point of the line's vertical middle."""
    text = str(text)
    if max_width is not None:
        text = fit_text(font, text, max_width)
    image = font.render(text, True, colour)
    rect = image.get_rect()
    if align == 'left':
        rect.midleft = position
    elif align == 'right':
        rect.midright = position
    else:
        rect.center = position
    surface.blit(image, rect)
    return rect


# ---------------------------------------------------------------------- buttons

class Button:
    """A tappable rectangle. The UI is rebuilt every frame, so buttons are cheap, short-lived objects."""

    def __init__(self, key: str, rect, label: str, action=None, colour=PANEL, text_colour=TEXT, enabled=True,
                 sublabel: str = None, icon=None):
        """icon: icon(surface, rect, background colour), drawn instead of the label."""
        self.key = key
        self.rect = pygame.Rect(rect)
        self.label = label
        self.sublabel = sublabel
        self.action = action
        self.colour = colour
        self.text_colour = text_colour
        self.enabled = enabled and action is not None
        self.icon = icon

    def hit(self, point: tuple) -> bool:
        return self.enabled and self.rect.collidepoint(point)

    def draw(self, surface, font, small_font, pressed: bool, radius: int) -> None:
        colour = self.colour if self.enabled else GREY
        if pressed and self.enabled:
            colour = tuple(min(255, channel + 40) for channel in colour)
        pygame.draw.rect(surface, colour, self.rect, border_radius=radius)
        if self.icon is not None:
            self.icon(surface, self.rect, colour)
            return
        text_colour = self.text_colour if self.enabled else TEXT_DIM
        width = self.rect.width - 2 * radius
        # a label that does not fit goes to the small font before being cut
        if font.size(self.label)[0] > width:
            font = small_font
        if not self.sublabel:
            draw_text(surface, font, self.label, text_colour, self.rect.center, 'centre', width)
            return
        draw_text(surface, font, self.label, text_colour,
                  (self.rect.centerx, self.rect.top + self.rect.height * 0.38), 'centre', width)
        # a long sublabel (a mode name) wraps on two lines when the button is tall enough
        line_height = small_font.get_linesize()
        lines = wrap_text(small_font, self.sublabel, width, 2 if self.rect.height >= 5 * line_height else 1)
        first = self.rect.top + self.rect.height * 0.72 - (len(lines) - 1) * line_height / 2
        for index, line in enumerate(lines):
            draw_text(surface, small_font, line, text_colour, (self.rect.centerx, first + index * line_height),
                      'centre')


def grid(area, columns: int, rows: int, gap: int) -> list:
    """Split area into columns x rows cells separated by gap pixels, row by row."""
    area = pygame.Rect(area)
    cell_width = (area.width - gap * (columns - 1)) / columns
    cell_height = (area.height - gap * (rows - 1)) / rows
    cells = []
    for row in range(rows):
        for column in range(columns):
            cells.append(pygame.Rect(int(area.left + column * (cell_width + gap)),
                                     int(area.top + row * (cell_height + gap)),
                                     int(cell_width), int(cell_height)))
    return cells
