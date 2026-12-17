"""What the "Create burn-ins" bar at the bottom of a Publish Capture shows.

Like capture_naming.py, this is deliberately its own small module: what a
studio wants burned into its review videos is a pipeline decision, not a
plugin decision, so a studio only has to edit `build_burnin_text` (and,
if it likes, the look constants below) — nothing else in the capture
pipeline needs to change.

Host-agnostic (no DCC imports): the same file is meant to be copied
unchanged into every DCC plugin, the way capture_naming.py already is.

`build_burnin_text(ctx)` returns the text for up to three slots of the
bar — "left", "center" and "right". A slot that is missing or empty is not
drawn. `ctx` is a plain dict with these keys:

    filename     the capture's file name without extension
                 (e.g. "MyShow_seq010_sh0100_v003_JDoe")
    extension    the capture's file extension, e.g. ".mp4"
    show         production name
    entities     list of entity names, e.g. ["ep01", "seq010", "sh0100"]
                 or ["Character", "Hero"] for an asset
    task_type    task type name, e.g. "Animation"
    version      int or None
    user         the artist token from capture_naming, e.g. "JDoe"
    camera       camera name, or "" when the viewport was captured
    fps          frames per second (float)
    first_frame  first captured frame (int)
    last_frame   last captured frame (int)
    date         today's date, "YYYY-MM-DD"

One token is filled in per frame by the encoder rather than here, because
it changes on every frame:

    {frame}      the scene frame number of the frame being shown

The default puts the file name on the left and a frame counter on the
right, e.g. "MyShow_seq010_sh0100_v003_JDoe.mp4" ... "1012 / 1100".
"""

import os
import sys

# Look of the bar. Height is relative to the video height so it scales
# with resolution; the text size follows the bar height.
BAR_HEIGHT_RATIO = 0.045
BAR_MIN_HEIGHT = 18
BAR_COLOR = "black@0.6"
TEXT_COLOR = "white"
TEXT_SIZE_RATIO = 0.6  # of the bar height
MARGIN_RATIO = 0.5  # of the bar height, left/right padding

# A studio can point this at its own font file (.ttf/.otf). When None, the
# first existing file from _SYSTEM_FONTS is used.
FONT_FILE = None

_SYSTEM_FONTS = {
    "win32": [
        r"C:\Windows\Fonts\arial.ttf",
        r"C:\Windows\Fonts\segoeui.ttf",
        r"C:\Windows\Fonts\calibri.ttf",
    ],
    "darwin": [
        "/System/Library/Fonts/Supplemental/Arial.ttf",
        "/Library/Fonts/Arial.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
    ],
    "linux": [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/TTF/DejaVuSans.ttf",
        "/usr/share/fonts/liberation/LiberationSans-Regular.ttf",
    ],
}


def build_burnin_text(ctx):
    """Studio hook: return {"left": str, "center": str, "right": str}."""
    slots = {"left": ctx.get("filename", "") + ctx.get("extension", "")}
    if ctx.get("last_frame") is not None:
        slots["right"] = "{frame} / %d" % ctx["last_frame"]
    return slots


def font_file():
    """The font file the burn-in text is drawn with, or None if none of
    the known system fonts exists (the caller then reports that)."""
    if FONT_FILE:
        return FONT_FILE if os.path.isfile(FONT_FILE) else None
    platform = "linux" if sys.platform.startswith("linux") else sys.platform
    for candidate in _SYSTEM_FONTS.get(platform, []):
        if os.path.isfile(candidate):
            return candidate
    return None


def bar_metrics(video_height):
    """(bar_height, font_size, margin) in pixels for a video `video_height` tall."""
    bar = max(BAR_MIN_HEIGHT, int(round(video_height * BAR_HEIGHT_RATIO)))
    return bar, max(8, int(round(bar * TEXT_SIZE_RATIO))), max(4, int(round(bar * MARGIN_RATIO)))
