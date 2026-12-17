"""Resolve spoken window placements against macOS usable display rectangles."""

import re

from AppKit import NSScreen


LAYOUT_COMMANDS = {'tile_left', 'tile_right', 'other_screen'}


def layout_steps(goal):
    """Accept a single placement or two named apps on opposite sides."""

    match = re.fullmatch(
        r'\s*(?:please\s+)?(?:put|move|place|tile|snap)\s+(.+?)\s+(?:on|to)\s+(?:the\s+|my\s+)?'
        r'(left|right|other\s+(?:monitor|screen|display))(?:\s+(?:side|half))?'
        r'(?:\s+and\s+(.+?)\s+(?:on|to)\s+(?:the\s+)?(left|right)(?:\s+(?:side|half))?)?[.!?]*\s*',
        goal.casefold())
    if not match:
        return []
    first, side, second, opposite = match.groups()
    if second and {side, opposite} != {'left', 'right'}:
        return []
    steps = [(first, 'other_screen' if side.startswith('other') else 'tile_' + side)]
    if second:
        steps.append((second, 'tile_' + opposite))
    return steps


def visible_frames(*, inset_bottom=False):
    """Convert bottom-left AppKit coordinates to top-left Accessibility points."""

    screens = NSScreen.screens()
    if not screens:
        return []
    top = screens[0].frame().size.height
    frames = []
    for screen in screens:
        (x, y), (width, height) = screen.visibleFrame()
        # AX sizing keeps one point clear above a bottom Dock.
        inset = int(inset_bottom and y > screen.frame().origin.y)
        frames.append((x, top - y - height, width, height - inset))
    return frames


def destination(frame, command, paired):
    """Keep pairs on the primary display. A single window uses its current display."""

    frames = visible_frames(inset_bottom=command != 'other_screen')
    if not frames:
        return None
    x, y, w, h = frame
    current = [item for item in frames if item[0] <= x + w / 2 < item[0] + item[2]
               and item[1] <= y + h / 2 < item[1] + item[3]]
    if not paired and len(current) != 1:
        return None
    if command == 'other_screen':
        if len(frames) != 2:
            return None
        left, top, width, height = next(item for item in frames if item != current[0])
        w, h = min(w, width), min(h, height)
        return left + (width - w) // 2, top + (height - h) // 2, w, h
    left, top, width, height = frames[0] if paired else current[0]
    half = width // 2
    if command == 'tile_left':
        return left, top, half, height
    return left + half, top, width - half, height
