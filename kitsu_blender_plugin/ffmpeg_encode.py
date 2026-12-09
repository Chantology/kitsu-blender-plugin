"""Encodes a capture's PNG frames (plus optional audio and burn-ins) into
the H.264 MP4 that Kitsu plays in the browser.

Host-agnostic (no DCC imports) and meant to be copied unchanged into every
DCC plugin: every DCC renders its frames itself — so the frames carry that
DCC's own resolution and color management — and this module turns them
into the same kind of video everywhere, with the same burn-in look and the
same audio handling.

ffmpeg comes from the plugin's preferences (an explicit path) or else the
system PATH, and is checked *before* any capture UI opens, including that
it has the libx264 encoder (LGPL-only builds don't). When there is none at
all, `find_ffmpeg` raises FFmpegNotFound, and a host with its own encoder
(Blender) can use that instead.

Split into a pure `build_command` (unit-tested without ffmpeg installed)
and an `Encoder` that runs it in the background and reports progress
from ffmpeg's own `-progress` output, so the host UI stays responsive and
can cancel.
"""

import os
import queue
import shutil
import subprocess
import sys
import threading

# Prevents a console window from flashing up on Windows each time ffmpeg
# is launched; CREATE_NO_WINDOW doesn't exist on other platforms.
_SUBPROCESS_FLAGS = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0

_EXE_NAME = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"

# Visually lossless for review and still small enough to upload quickly.
CRF = 18
PRESET = "medium"

_verified = {}  # exe path -> error message ("" when fine), per process


class FFmpegError(Exception):
    """A specific, user-facing reason ffmpeg can't be used or failed."""


class FFmpegNotFound(FFmpegError):
    """No ffmpeg is set in the preferences and none is on the PATH. A host
    with its own encoder (Blender) falls back to that; any other
    FFmpegError means an ffmpeg was found but can't be used, which is
    reported rather than silently worked around."""


def _candidate(preferred_path):
    if preferred_path:
        path = os.path.expanduser(preferred_path.strip().strip('"'))
        if os.path.isdir(path):
            path = os.path.join(path, _EXE_NAME)
        return path
    return shutil.which("ffmpeg")


def find_ffmpeg(preferred_path=""):
    """Return a usable ffmpeg executable path or raise FFmpegError.

    `preferred_path` (the plugin preference; may be a file or a folder)
    wins over PATH. The executable is run once per process to make sure
    it really is a working ffmpeg with libx264.
    """
    exe = _candidate(preferred_path)
    if not exe:
        raise FFmpegNotFound(
            "ffmpeg was not found. Install ffmpeg (https://ffmpeg.org/) and "
            "either put it on your system PATH or set its path in the Kitsu "
            "add-on preferences."
        )
    if not os.path.isfile(exe):
        raise FFmpegError(f"The ffmpeg set in the preferences does not exist: {exe}")

    if exe not in _verified:
        _verified[exe] = _verify(exe)
    if _verified[exe]:
        raise FFmpegError(_verified[exe])
    return exe


def _verify(exe):
    try:
        result = subprocess.run(
            [exe, "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            timeout=20,
            creationflags=_SUBPROCESS_FLAGS,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"Could not run ffmpeg ({exe}): {exc}"
    if result.returncode != 0:
        return f"ffmpeg ({exe}) did not run correctly."
    if "libx264" not in result.stdout:
        return (
            f"This ffmpeg build ({exe}) has no H.264 encoder (libx264). "
            "Install a full (GPL) ffmpeg build."
        )
    return ""


# ---------------------------------------------------------------------------
# Command building (pure)
# ---------------------------------------------------------------------------


def escape_filter_path(path):
    """Quote a file path for use as a filter option value, e.g.
    fontfile='C\\:/Windows/Fonts/arial.ttf'. Forward slashes avoid
    backslash escaping altogether (Windows accepts them); ':' separates
    filter options and a "'" ends the quoted value, so both are escaped."""
    path = path.replace("\\", "/").replace(":", "\\:").replace("'", "'\\''")
    return f"'{path}'"


def expand_burnin_text(text, first_frame):
    """Turn a burn-in string into drawtext's expansion syntax.

    Literal text is escaped (a backslash or '%' would otherwise start an
    escape/expansion) and the `{frame}` token becomes ffmpeg's per-frame
    counter, offset so it shows scene frame numbers. Returns
    (text, needs_expansion)."""
    parts = text.split("{frame}")
    escaped = [p.replace("\\", "\\\\").replace("%", "\\%") for p in parts]
    if len(parts) == 1:
        return text, False
    counter = "%{eif:n+" + str(int(first_frame)) + ":d}"
    return counter.join(escaped), True


def burnin_filters(video_width, video_height, slots, font_file, first_frame, write_text_file, metrics, colors):
    """drawbox + drawtext filters for the bottom burn-in bar.

    `slots` is {"left"|"center"|"right": text}; `write_text_file(slot, text)`
    writes `text` to a file and returns its path — text goes through
    `textfile=` rather than `text=` so no filtergraph escaping of the
    artist-facing text itself is ever needed. `metrics` is
    (bar_height, font_size, margin), `colors` (bar_color, text_color).
    """
    bar, size, margin = metrics
    bar_color, text_color = colors
    filters = [f"drawbox=x=0:y={video_height - bar}:w={video_width}:h={bar}:color={bar_color}:t=fill"]
    text_y = video_height - bar + (bar - size) // 2
    x_for = {
        "left": str(margin),
        "center": "(w-text_w)/2",
        "right": f"w-text_w-{margin}",
    }
    for slot in ("left", "center", "right"):
        text = (slots or {}).get(slot) or ""
        if not text.strip():
            continue
        content, expand = expand_burnin_text(text, first_frame)
        text_path = write_text_file(slot, content)
        filters.append(
            "drawtext="
            f"fontfile={escape_filter_path(font_file)}:"
            f"textfile={escape_filter_path(text_path)}:"
            f"expansion={'normal' if expand else 'none'}:"
            f"fontsize={size}:fontcolor={text_color}:"
            f"x={x_for[slot]}:y={text_y}"
        )
    return filters


def build_command(
    ffmpeg,
    sequence_pattern,
    fps,
    output_path,
    start_number=0,
    audio_path=None,
    extra_filters=None,
):
    """The ffmpeg argument list for one capture encode.

    `sequence_pattern` is a printf-style ('%06d') PNG sequence starting at
    `start_number`. `audio_path` (WAV, already cut to the captured range)
    is muxed as AAC when given. `extra_filters` (e.g. from
    `burnin_filters`) run after the even-size scale, so the bar is drawn
    on the final pixel grid.
    """
    command = [
        ffmpeg,
        "-hide_banner",
        "-y",
        "-nostats",
        "-progress", "pipe:1",
        "-framerate", f"{float(fps):g}",
        "-start_number", str(int(start_number)),
        "-i", sequence_pattern,
    ]
    if audio_path:
        command += ["-i", audio_path]

    # libx264 in yuv420p needs even dimensions; scene resolutions don't
    # guarantee that. Rounds down by at most one pixel.
    filters = ["scale=trunc(iw/2)*2:trunc(ih/2)*2"] + list(extra_filters or [])
    command += ["-vf", ",".join(filters)]

    command += ["-map", "0:v:0"]
    if audio_path:
        command += ["-map", "1:a:0", "-c:a", "aac", "-b:a", "192k", "-shortest"]

    command += [
        "-c:v", "libx264",
        "-preset", PRESET,
        "-crf", str(CRF),
        "-pix_fmt", "yuv420p",
        "-r", f"{float(fps):g}",
        "-movflags", "+faststart",
        output_path,
    ]
    return command


# ---------------------------------------------------------------------------
# Running
# ---------------------------------------------------------------------------


class Encoder:
    """Runs one ffmpeg command in the background.

    Poll `poll()` from the host's UI loop: it returns None while running,
    then True on success; on failure it raises FFmpegError with the tail
    of ffmpeg's log. `progress` is 0..1 based on encoded frames out of
    `frame_count`.
    """

    def __init__(self, command, frame_count):
        self.command = command
        self.frame_count = max(1, int(frame_count))
        self.progress = 0.0
        self._lines = queue.Queue()
        self._stderr_tail = []
        self._process = None
        self._cancelled = False

    def start(self):
        try:
            self._process = subprocess.Popen(
                self.command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                stdin=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=_SUBPROCESS_FLAGS,
            )
        except OSError as exc:
            raise FFmpegError(f"Could not start ffmpeg: {exc}") from exc
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()

    def _read_stdout(self):
        for line in self._process.stdout:
            self._lines.put(line.strip())

    def _read_stderr(self):
        for line in self._process.stderr:
            self._stderr_tail.append(line.rstrip())
            del self._stderr_tail[:-15]

    def poll(self):
        while True:
            try:
                line = self._lines.get_nowait()
            except queue.Empty:
                break
            if line.startswith("frame="):
                try:
                    done = int(line.split("=", 1)[1])
                except ValueError:
                    continue
                self.progress = min(1.0, done / self.frame_count)

        code = self._process.poll()
        if code is None:
            return None
        if self._cancelled:
            raise FFmpegError("Encoding was cancelled.")
        if code != 0:
            tail = "\n".join(self._stderr_tail[-10:])
            raise FFmpegError(f"ffmpeg failed to encode the video:\n{tail}")
        self.progress = 1.0
        return True

    def cancel(self):
        self._cancelled = True
        if self._process is not None and self._process.poll() is None:
            self._process.kill()
