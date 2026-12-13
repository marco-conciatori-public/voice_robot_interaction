"""
The HUD screen of the touch panel (panel_app.py): the arm camera full screen, darkened, with the robot's data over
it, after the design canvas "Mantis panel: fun ideas" (2 · HUD mode):

- top left: MANTIS, the mode, the camera's frame rate;
- top right: the eyes, small, with the same mood as the face;
- centre: artificial horizon and reticle (the IMU's roll and pitch), the heading;
- right: gauges (battery, RDK X3 CPU and temperature, Jetson CPU);
- left: where the vision mode's target is in the RDK X3 camera's image (that camera is not the one behind, the
  arm camera is: the boxes would not match it), and the lidar's obstacles around the robot (a radar; with the
  lidar off, a box that says so: an empty radar would look like a clear way);
- bottom: the voice, as bars that follow the microphone or the answer being spoken.

Everything is sized in millimetres of the real screen (ui.Geometry), like the rest of the panel.

Each part draws only inside its own rectangle and says what it drew (its content): on the same camera frame, a
part whose content did not change looks the same as before, and panel_app presents only the parts that changed
(rotating the whole HUD onto the display costs the Jetson ~13 ms a frame).
"""

import math
from dataclasses import dataclass, field

import pygame

from robot_link import panel
from panel import ui
from panel.eyes import draw_eyes, EyeSprites, Look
from panel.mood import Mood

_BAR_SHAPE = (10, 22, 34, 18, 40, 28, 44, 16, 30, 38, 20, 42, 26, 36, 14, 32, 40, 22, 28, 18, 34, 12, 24, 8)
_GRID = (14, 30, 22)
_DIM_LINE = (40, 80, 45)
_RADAR_TEXT_WIDTH = 34  # mm, 'LIDAR · nearest 0.25 m'


@dataclass
class HudData:
    """What the HUD shows, gathered by panel_app from the statuses."""
    robot: dict = None          # the RDK X3 main app's 'robot' status, None if unreachable
    system: dict = None         # the RDK X3 supervisor's status
    jetson: dict = field(default_factory=dict)  # panel_app.JetsonStats.read()
    voice: dict = None          # the Jetson main program's 'voice' status, None if unreachable
    mood: Mood = None
    look: Look = None
    squash: float = 1.0
    battery: tuple = None       # (voltage, percent), None if unknown
    frame: object = None        # pygame surface of the arm camera, already scaled to the area
    frame_note: str = ''        # the camera's frame rate, or why there is no frame
    alert: tuple = None         # (text, colour): a link down


class TextCache:
    """Rendered texts, kept between frames: the HUD redraws the same few strings ten times a second."""

    def __init__(self, max_entries: int = 400):
        self.max_entries = max_entries
        self._cache = {}

    def render(self, font, text, colour):
        key = (id(font), str(text), tuple(colour))
        image = self._cache.get(key)
        if image is None:
            if len(self._cache) >= self.max_entries:
                self._cache.clear()
            image = font.render(str(text), True, colour)
            self._cache[key] = image
        return image

    def draw(self, surface, font, text, colour, position, align='left', max_width=None):
        text = str(text)
        if max_width is not None:
            text = ui.fit_text(font, text, max_width)
        image = self.render(font, text, colour)
        rect = image.get_rect()
        if align == 'left':
            rect.midleft = position
        elif align == 'right':
            rect.midright = position
        else:
            rect.center = position
        surface.blit(image, rect)
        return rect


def mono_font(size: int):
    """A monospaced font for the HUD's numbers, the default one if none is installed."""
    path = pygame.font.match_font('dejavusansmono,consolas,liberationmono,couriernew')
    return pygame.font.Font(path, size)


def ring_points(centre, radius_outer, radius_inner, fraction, steps=None):
    """Polygon of a thick arc from the top, clockwise, over fraction of the circle."""
    fraction = max(0.0, min(1.0, fraction))
    steps = steps or max(2, int(48 * fraction))
    outer, inner = [], []
    for index in range(steps + 1):
        angle = 2 * math.pi * fraction * index / steps
        sin, cos = math.sin(angle), math.cos(angle)
        outer.append((centre[0] + radius_outer * sin, centre[1] - radius_outer * cos))
        inner.append((centre[0] + radius_inner * sin, centre[1] - radius_inner * cos))
    return outer + inner[::-1]


def level_colour(fraction, warning=0.7, danger=0.9, low_is_bad=False):
    if low_is_bad:
        return ui.RED if fraction < 0.2 else ui.AMBER if fraction < 0.4 else ui.ACCENT
    return ui.RED if fraction >= danger else ui.AMBER if fraction >= warning else ui.ACCENT


def voice_bar_heights(mood: Mood, now: float, count: int = len(_BAR_SHAPE)) -> tuple:
    """Heights 0-1 of the voice bars: the design's shape, scaled by the loudness, with a wobble; () when the voice
    is quiet."""
    if mood is None or mood.bars is None:
        return ()
    level = max(0.0, min(1.0, mood.level))
    heights = []
    for index in range(count):
        shape = _BAR_SHAPE[index % len(_BAR_SHAPE)] / 44
        wobble = 0.75 + 0.25 * math.sin(now * 9 + index * 1.7)
        heights.append(round(max(0.08, shape * wobble * (0.15 + 0.85 * level)), 2))
    return tuple(heights)


def draw_voice_bars(surface, rect, heights, colour) -> None:
    rect = pygame.Rect(rect)
    count = len(_BAR_SHAPE)
    pitch = rect.width / count
    bar = max(2, int(pitch * 0.55))
    for index in range(count):
        height = heights[index] if index < len(heights) else 0.08
        bar_height = max(bar, int(rect.height * height))
        x = rect.left + int(index * pitch + (pitch - bar) / 2)
        pygame.draw.rect(surface, colour if heights else _DIM_LINE,
                         (x, rect.centery - bar_height // 2, bar, bar_height), border_radius=bar // 2)


class Hud:
    def __init__(self, geometry: ui.Geometry, font, small_font, big_font, colour=ui.ACCENT,
                 sprites: EyeSprites = None):
        self.geometry = geometry
        mm = geometry.mm
        self.font = font
        self.small_font = small_font
        self.big_font = big_font
        self.mono = mono_font(mm(2.9))
        self.mono_small = mono_font(mm(2.3))
        self.colour = tuple(colour)
        self.sprites = sprites or EyeSprites()
        self.text = TextCache()

    # ------------------------------------------------------------------ layout

    def layout(self, area) -> dict:
        mm = self.geometry.mm
        area = pygame.Rect(area)
        pad = mm(2.5)
        eyes = pygame.Rect(0, 0, mm(26), mm(10))
        eyes.topright = (area.right - pad, area.top + pad)
        title = pygame.Rect(area.left + pad + mm(1), area.top + pad, eyes.left - mm(2) - area.left - pad, mm(12))
        if area.width > area.height:
            gauges = pygame.Rect(area.right - pad - mm(24), eyes.bottom + mm(3), mm(24), mm(4 * 8.6))
            radar = pygame.Rect(area.left + pad + mm(1), area.bottom - pad - mm(4) - mm(18), mm(18), mm(18))
            vision = pygame.Rect(area.left + pad + mm(1), title.bottom + mm(4.5), mm(18), mm(13.5))
            centre = pygame.Rect(radar.right + mm(4), title.bottom, gauges.left - radar.right - mm(8),
                                 area.bottom - title.bottom - mm(15))
            voice = pygame.Rect(centre.left, area.bottom - pad - mm(11), centre.width, mm(11))
            gauge_columns = 1
        else:
            centre = pygame.Rect(area.left + pad, title.bottom + mm(1), area.width - 2 * pad, mm(30))
            gauges = pygame.Rect(area.left + pad, centre.bottom + mm(2), area.width - 2 * pad, mm(2 * 8.6))
            radar = pygame.Rect(area.left + pad + mm(1), area.bottom - pad - mm(4) - mm(18), mm(18), mm(18))
            vision = pygame.Rect(0, 0, mm(18), mm(13.5))
            vision.bottomright = (area.right - pad - mm(1), radar.bottom)
            voice = pygame.Rect(area.left + pad, gauges.bottom + mm(2), area.width - 2 * pad,
                                max(mm(6), radar.top - mm(2) - gauges.bottom - mm(2)))
            gauge_columns = 2
        return {'area': area, 'pad': pad, 'eyes': eyes, 'title': title, 'gauges': gauges, 'radar': radar,
                'vision': vision, 'centre': centre, 'voice': voice, 'gauge_columns': gauge_columns,
                'alert_y': area.bottom - pad - mm(14)}

    def part_rects(self, rects: dict) -> dict:
        """Where each part may draw, its texts included (it is clipped to it)."""
        mm = self.geometry.mm
        area, title, vision, radar = rects['area'], rects['title'], rects['vision'], rects['radar']
        alert = pygame.Rect(area.left, 0, area.width, mm(7))
        alert.centery = rects['alert_y']
        parts = {
            'title': pygame.Rect(title.left, title.top - mm(1), title.width, title.height + mm(2)),
            'eyes': rects['eyes'],
            'horizon': rects['centre'],
            'gauges': rects['gauges'],
            # the label above the box, the target below it
            'vision': pygame.Rect(vision.left, vision.top - mm(3.5), vision.width + mm(6), vision.height + mm(7.5)),
            # the nearest obstacle below the radar, wider than it
            'radar': pygame.Rect(radar.left, radar.top, max(radar.width, _RADAR_TEXT_WIDTH * mm(1)),
                                 radar.height + mm(4.5)),
            'voice': rects['voice'],
            'alert': alert,
        }
        return {name: rect.clip(area) for name, rect in parts.items()}

    # ------------------------------------------------------------------ drawing

    def draw(self, surface, area, data: HudData, now: float) -> dict:
        """Draw the HUD in area. Returns {part: (rect, content)}: on the same camera frame (data.frame), a part
        whose rect and content are the same as in the previous frame looks the same."""
        rects = self.layout(area)
        area = rects['area']
        previous_clip = surface.get_clip()
        surface.set_clip(area)
        if data.frame is not None:
            frame = data.frame
            surface.fill(ui.FACE_BACKGROUND, area)
            surface.blit(frame, frame.get_rect(center=area.center))
        else:
            self.draw_grid(surface, area)
        self.draw_corners(surface, area)
        bounds = self.part_rects(rects)
        drawers = {
            'title': lambda: self.draw_title(surface, rects['title'], data),
            'eyes': lambda: self.draw_mini_eyes(surface, rects['eyes'], data),
            'horizon': lambda: self.draw_horizon(surface, rects['centre'], get(data.robot, 'attitude')),
            'gauges': lambda: self.draw_gauges(surface, rects['gauges'], rects['gauge_columns'], data),
            'vision': lambda: self.draw_vision(surface, rects['vision'], data.robot),
            'radar': lambda: self.draw_radar(surface, rects['radar'], data.robot, now),
            'voice': lambda: self.draw_voice(surface, rects['voice'], data, now),
            'alert': lambda: self.draw_alert(surface, (area.centerx, rects['alert_y']), data.alert),
        }
        parts = {}
        for name, drawer in drawers.items():
            surface.set_clip(bounds[name])
            parts[name] = (bounds[name], drawer())
        surface.set_clip(previous_clip)
        return parts

    def draw_alert(self, surface, centre, alert):
        if alert is not None:
            self.text.draw(surface, self.font, alert[0], alert[1], centre, 'centre')
        return alert

    def draw_grid(self, surface, area) -> None:
        surface.fill(ui.FACE_BACKGROUND, area)
        step = self.geometry.mm(3.5)
        for x in range(area.left, area.right, step):
            pygame.draw.line(surface, _GRID, (x, area.top), (x, area.bottom))
        for y in range(area.top, area.bottom, step):
            pygame.draw.line(surface, _GRID, (area.left, y), (area.right, y))

    def draw_corners(self, surface, area) -> None:
        mm = self.geometry.mm
        arm, inset, width = mm(3), mm(1.3), max(2, mm(0.2))
        colour = tuple(channel * 6 // 10 for channel in self.colour)
        for corner_x, corner_y, dx, dy in ((area.left + inset, area.top + inset, 1, 1),
                                          (area.right - inset, area.top + inset, -1, 1),
                                          (area.left + inset, area.bottom - inset, 1, -1),
                                          (area.right - inset, area.bottom - inset, -1, -1)):
            pygame.draw.line(surface, colour, (corner_x, corner_y), (corner_x + dx * arm, corner_y), width)
            pygame.draw.line(surface, colour, (corner_x, corner_y), (corner_x, corner_y + dy * arm), width)

    def draw_title(self, surface, rect, data: HudData):
        mm = self.geometry.mm
        robot = data.robot
        self.text.draw(surface, self.big_font, 'MANTIS', self.colour, (rect.left, rect.top + mm(2.6)),
                       max_width=rect.width)
        if robot is None:
            line = 'RDK X3 MAIN APP DOWN'
        else:
            words = [str(robot.get('mode') or '').replace('_', ' ')]
            if robot.get('sub_mode'):
                words.append(str(robot['sub_mode']).replace('_', ' '))
            if robot.get('sub_mode') == panel.SUB_MODE_VISION:
                words.append(f'target {robot.get("target")}')
            line = ' · '.join(word.upper() for word in words if word)
        self.text.draw(surface, self.mono, line, ui.FACE_TEXT, (rect.left, rect.top + mm(6.6)), max_width=rect.width)
        self.text.draw(surface, self.mono_small, f'ARM CAMERA · {data.frame_note}', ui.FACE_DIM,
                       (rect.left, rect.top + mm(9.8)), max_width=rect.width)
        return line, data.frame_note

    def draw_mini_eyes(self, surface, rect, data: HudData):
        if data.look is None:
            return None
        pygame.draw.rect(surface, ui.FACE_BACKGROUND, rect, border_radius=self.geometry.mm(1.5))
        colour = ui.GREY if data.mood is not None and data.mood.name == 'offline' else self.colour
        draw_eyes(surface, rect.inflate(-self.geometry.mm(1.5), -self.geometry.mm(1)), data.look, data.squash,
                  colour, ui.FACE_BACKGROUND, self.sprites, glow=False)
        return data.look, round(data.squash, 2), colour

    def draw_horizon(self, surface, rect, attitude):
        mm = self.geometry.mm
        centre = rect.center
        colour = self.colour
        radius = mm(4)
        width = max(2, mm(0.2))
        # reticle
        pygame.draw.circle(surface, colour, centre, radius, width)
        for dx, dy in ((0, -1), (0, 1), (-1, 0), (1, 0)):
            start = (centre[0] + dx * (radius - mm(1.2)), centre[1] + dy * (radius - mm(1.2)))
            end = (centre[0] + dx * (radius + mm(1.6)), centre[1] + dy * (radius + mm(1.6)))
            pygame.draw.line(surface, colour, start, end, width)
        if not isinstance(attitude, dict):
            self.text.draw(surface, self.mono_small, 'IMU --', ui.FACE_DIM,
                           (rect.left, centre[1] - radius - mm(3)))
            return None
        roll = float(attitude.get('roll') or 0.0)
        pitch = float(attitude.get('pitch') or 0.0)
        yaw = attitude.get('yaw')
        # the horizon tilts against the robot's roll and drops when its front rises, as from a cockpit
        per_degree = mm(0.5)
        half = rect.width * 0.42
        angle = math.radians(-roll)
        direction = (math.cos(angle), math.sin(angle))
        normal = (-direction[1], direction[0])
        offset = max(-rect.height / 2, min(rect.height / 2, pitch * per_degree))
        for rung, length, line_width, shade in ((0, half, width, colour), (10, half * 0.25, 1, _DIM_LINE),
                                                (-10, half * 0.25, 1, _DIM_LINE)):
            shift = offset - rung * per_degree
            middle = (centre[0] + normal[0] * shift, centre[1] + normal[1] * shift)
            if abs(middle[1] - centre[1]) > rect.height / 2:
                continue
            start = (middle[0] - direction[0] * length, middle[1] - direction[1] * length)
            end = (middle[0] + direction[0] * length, middle[1] + direction[1] * length)
            pygame.draw.line(surface, shade, start, end, line_width)
        self.text.draw(surface, self.mono_small, f'ROLL {round(roll):+d}° · PITCH {round(pitch):+d}°', colour,
                       (centre[0], centre[1] - radius - mm(3.5)), 'centre', max_width=rect.width)
        if yaw is not None:
            self.text.draw(surface, self.mono_small, f'HDG {float(yaw) % 360:03.0f}°', colour,
                           (centre[0], centre[1] + radius + mm(3.5)), 'centre', max_width=rect.width)
        return roll, pitch, yaw

    def gauge_values(self, data: HudData) -> list:
        """(value text, label, fraction 0-1 or None, colour) of each gauge."""
        system, jetson = data.system or {}, data.jetson or {}
        gauges = []
        if data.battery is not None:
            voltage, percent = data.battery
            gauges.append((f'{voltage:.1f} V', 'BATTERY', percent / 100,
                           level_colour(percent / 100, low_is_bad=True)))
        else:
            gauges.append(('-- V', 'BATTERY', None, ui.FACE_DIM))
        for value, label, top, unit in ((system.get('cpu_percent'), 'RDK X3 CPU', 100, '%'),
                                        (system.get('temperature_c'), 'RDK X3 TEMP', 90, '°C'),
                                        (jetson.get('cpu_percent'), 'JETSON CPU', 100, '%')):
            if value is None:
                gauges.append((f'--{unit}', label, None, ui.FACE_DIM))
            else:
                gauges.append((f'{value:.0f}{unit}', label, value / top, level_colour(value / top)))
        return gauges

    def draw_gauges(self, surface, rect, columns: int, data: HudData):
        mm = self.geometry.mm
        gauges = self.gauge_values(data)
        rows = -(-len(gauges) // columns)
        cells = ui.grid(rect, columns, rows, mm(1))
        radius = mm(3)
        for (value, label, fraction, colour), cell in zip(gauges, cells):
            centre = (cell.left + radius, cell.centery)
            pygame.draw.circle(surface, _DIM_LINE, centre, radius, max(2, mm(0.6)))
            if fraction is not None and fraction > 0.005:
                pygame.draw.polygon(surface, colour, ring_points(centre, radius, radius - mm(0.7), fraction))
            x = centre[0] + radius + mm(2)
            self.text.draw(surface, self.mono, value, ui.FACE_TEXT, (x, cell.centery - mm(1.4)),
                           max_width=cell.right - x)
            self.text.draw(surface, self.mono_small, label, ui.FACE_DIM, (x, cell.centery + mm(1.8)),
                           max_width=cell.right - x)
        return tuple(gauges)

    def draw_vision(self, surface, rect, robot):
        mm = self.geometry.mm
        vision = get(robot, 'vision')
        if not isinstance(vision, dict):
            return None
        pygame.draw.rect(surface, ui.FACE_BACKGROUND, rect)
        pygame.draw.rect(surface, _DIM_LINE, rect, 1)
        centre = rect.center
        pygame.draw.line(surface, _DIM_LINE, (centre[0] - mm(1), centre[1]), (centre[0] + mm(1), centre[1]))
        pygame.draw.line(surface, _DIM_LINE, (centre[0], centre[1] - mm(1)), (centre[0], centre[1] + mm(1)))
        target = robot.get('target') or 'target'
        state = str(vision.get('state') or '').replace('_', ' ')
        seen = bool(vision.get('num_targets') and vision.get('target_x') is not None and (vision.get('age') or 0) < 1.5)
        box_centre = None
        if seen:
            # target_x > 0: left in the camera's image (robot_link/panel.py); the box shows the image as it is
            x = centre[0] - float(vision['target_x']) * rect.width / 2
            y = centre[1] + float(vision.get('target_y') or 0.0) * rect.height / 2
            box = pygame.Rect(0, 0, rect.width // 4, rect.height // 3)
            box.center = box_centre = (int(x), int(y))
            arm, width = mm(1.2), max(2, mm(0.25))
            for corner_x, corner_y, dx, dy in ((box.left, box.top, 1, 1), (box.right, box.top, -1, 1),
                                              (box.left, box.bottom, 1, -1), (box.right, box.bottom, -1, -1)):
                pygame.draw.line(surface, ui.AMBER, (corner_x, corner_y), (corner_x + dx * arm, corner_y), width)
                pygame.draw.line(surface, ui.AMBER, (corner_x, corner_y), (corner_x, corner_y + dy * arm), width)
            confidence = vision.get('confidence')
            text = f'{target} {confidence:.2f}' if confidence is not None else str(target)
            colour = ui.AMBER
        else:
            text = f'{state or "searching"} · {target}'
            colour = ui.FACE_DIM
        self.text.draw(surface, self.mono_small, 'VISION', ui.FACE_DIM, (rect.left, rect.top - mm(1.6)))
        self.text.draw(surface, self.mono_small, text, colour, (rect.left, rect.bottom + mm(1.8)),
                       max_width=rect.width + mm(6))
        return box_centre, text

    def draw_radar(self, surface, rect, robot, now: float):
        mm = self.geometry.mm
        lidar = get(robot, 'lidar')
        state = get(robot, 'lidar_listener')
        if not isinstance(lidar, dict) and state != 'active':
            return self.draw_lidar_off(surface, rect, robot, state)
        centre = rect.center
        radius = rect.width // 2
        pygame.draw.circle(surface, ui.FACE_BACKGROUND, centre, radius)
        for ring in (radius // 3, 2 * radius // 3):
            pygame.draw.circle(surface, _DIM_LINE, centre, ring, 1)
        pygame.draw.circle(surface, tuple(channel * 6 // 10 for channel in self.colour), centre, radius, 2)
        robot_marker = pygame.Rect(0, 0, mm(1.1), mm(1.5))
        robot_marker.center = centre
        pygame.draw.rect(surface, self.colour, robot_marker, border_radius=mm(0.3))
        if not isinstance(lidar, dict):
            # switched on, no scan reported yet
            text = 'LIDAR no data'
            self.text.draw(surface, self.mono_small, text, ui.FACE_DIM, (rect.left, rect.bottom + mm(2)),
                           max_width=_RADAR_TEXT_WIDTH * mm(1))
            return text
        # sweep: decoration, it says the lidar is running
        sweep = round((now / 3.0) % 1.0, 3)
        for trail in range(6):
            angle = 2 * math.pi * sweep - trail * 0.09
            shade = tuple(channel * (6 - trail) // 8 for channel in self.colour)
            end = (centre[0] + math.sin(angle) * (radius - 2), centre[1] - math.cos(angle) * (radius - 2))
            pygame.draw.line(surface, shade, centre, end, 2 if trail == 0 else 1)
        sector_angle = float(lidar.get('sector_angle') or 20)
        reach = float(lidar.get('range') or 2.0)
        nearest = None
        for index, distance in enumerate(lidar.get('distances') or []):
            if distance is None:
                continue
            nearest = distance if nearest is None else min(nearest, distance)
            # sectors counter-clockwise from the front; the front is up on the screen
            angle = math.radians((index + 0.5) * sector_angle)
            reach_fraction = min(1.0, max(0.0, distance / reach))
            point = (centre[0] - math.sin(angle) * reach_fraction * (radius - mm(1)),
                     centre[1] - math.cos(angle) * reach_fraction * (radius - mm(1)))
            colour = ui.RED if distance < 0.3 else ui.AMBER if distance < 0.6 else self.colour
            pygame.draw.circle(surface, colour, (int(point[0]), int(point[1])), mm(0.6))
        text = 'LIDAR · clear' if nearest is None else f'LIDAR · nearest {nearest:.2f} m'
        self.text.draw(surface, self.mono_small, text, ui.FACE_TEXT, (rect.left, rect.bottom + mm(2)),
                       max_width=_RADAR_TEXT_WIDTH * mm(1))
        return sweep, tuple(lidar.get('distances') or ()), sector_angle, reach, text

    def draw_lidar_off(self, surface, rect, robot, state):
        """The lidar is off, starting, or its state unknown (main app down): no radar, a box that says it."""
        mm = self.geometry.mm
        word = 'UNKNOWN' if robot is None else 'STARTING' if state == 'processing' else 'INACTIVE'
        pygame.draw.rect(surface, ui.FACE_BACKGROUND, rect, border_radius=mm(1))
        pygame.draw.rect(surface, _DIM_LINE, rect, max(1, mm(0.2)), border_radius=mm(1))
        self.text.draw(surface, self.mono_small, 'LIDAR', ui.FACE_DIM, (rect.centerx, rect.centery - mm(2)),
                       'centre', max_width=rect.width - mm(1))
        self.text.draw(surface, self.mono_small, word, ui.AMBER if word == 'STARTING' else ui.FACE_TEXT,
                       (rect.centerx, rect.centery + mm(2)), 'centre', max_width=rect.width - mm(1))
        return word

    def draw_voice(self, surface, rect, data: HudData, now: float):
        mm = self.geometry.mm
        mood, voice = data.mood, data.voice
        heights = voice_bar_heights(mood, now)
        colour = ui.AMBER if mood is not None and mood.bars == 'listening' else self.colour
        bars = pygame.Rect(rect.left + rect.width // 6, rect.top, rect.width * 2 // 3, rect.height - mm(4))
        draw_voice_bars(surface, bars, heights, colour)
        if voice is None:
            text, text_colour = 'VOICE · Jetson main program down', ui.AMBER
        elif not voice.get('enabled', True):
            text, text_colour = 'VOICE off', ui.FACE_DIM
        else:
            state = voice.get('state') or 'idle'
            if mood is not None and mood.bars == 'speaking':
                state = 'speaking'
            text = {'idle': 'VOICE · push to talk'}.get(state, state.upper())
            text_colour = ui.FACE_TEXT if state != 'idle' else ui.FACE_DIM
        self.text.draw(surface, self.mono_small, text, text_colour, (rect.centerx, rect.bottom - mm(1.5)), 'centre',
                       max_width=rect.width)
        return heights, colour, text, text_colour


def get(dictionary, *keys):
    for key in keys:
        if not isinstance(dictionary, dict):
            return None
        dictionary = dictionary.get(key)
    return dictionary
