"""Publish Capture's fallback video encoder: Blender's own built-in ffmpeg.

Used when no external ffmpeg is installed (see ffmpeg_encode.find_ffmpeg),
so a capture works out of the box. It takes the same inputs as the
external encoder — the PNG frames Blender already rendered, the audio
mixdown WAV, the burn-in text — and builds the same kind of H.264 MP4:

- a temporary, hidden scene whose Video Sequencer holds the PNG sequence,
  the WAV and (optionally) the burn-in bar as a color strip plus text
  strips, laid out like the ffmpeg bar (capture_burnins decides text and
  look for both encoders);
- color management on that scene is a pass-through (Standard view, sRGB
  everywhere), because the frames are already display-referred with the
  artist's scene color management — applying it again would shift colors;
- rendered with render.render(animation=True) to FFMPEG/MPEG-4/H.264/AAC,
  then the scene (and any font it loaded) is removed again.

Differences to the external encoder, by nature of Blender: the encode runs
on Blender's main thread, so Blender is busy for that step (seconds for
typical review lengths) and it can't be cancelled midway; progress jumps
from 0 to 100% when it's done. Frame rendering before it stays responsive
and cancellable either way.

The object follows ffmpeg_encode.Encoder's interface (start / poll /
cancel / progress) so capture_job drives both the same way.
"""

import os

import bpy

from . import capture_burnins

_SCENE_NAME = "kitsu_capture_encode"

_NAMED_COLORS = {
    "black": (0.0, 0.0, 0.0),
    "white": (1.0, 1.0, 1.0),
    "gray": (0.5, 0.5, 0.5),
    "grey": (0.5, 0.5, 0.5),
    "red": (1.0, 0.0, 0.0),
    "green": (0.0, 0.5, 0.0),
    "blue": (0.0, 0.0, 1.0),
    "yellow": (1.0, 1.0, 0.0),
}

# Sequencer channels, bottom to top.
_CH_FRAMES, _CH_AUDIO, _CH_BAR = 1, 2, 3
_CH_TEXT = {"left": 4, "center": 5, "right": 6}


class BlenderEncodeError(Exception):
    """A user-facing reason Blender's built-in encode failed."""


def parse_color(spec, default):
    """An ffmpeg-style color ("black@0.6", "white", "#202020", "0x202020@0.8")
    as (r, g, b, a) floats, so capture_burnins' look constants work for
    both encoders. Unknown names fall back to `default`."""
    text = (spec or "").strip().lower()
    alpha = 1.0
    if "@" in text:
        text, _, alpha_text = text.partition("@")
        try:
            alpha = max(0.0, min(1.0, float(alpha_text)))
        except ValueError:
            pass
    hex_text = text[1:] if text.startswith("#") else text[2:] if text.startswith("0x") else None
    if hex_text is not None and len(hex_text) == 6:
        try:
            rgb = tuple(int(hex_text[i : i + 2], 16) / 255.0 for i in (0, 2, 4))
        except ValueError:
            return default
        return rgb + (alpha,)
    if text in _NAMED_COLORS:
        return _NAMED_COLORS[text] + (alpha,)
    return default


def _fps_and_base(fps):
    """Blender stores the frame rate as fps / fps_base (23.976 = 24 / 1.001)."""
    whole = max(1, int(round(fps)))
    return whole, whole / float(fps)


class BlenderEncoder:
    stage_text = "Encoding video with Blender's built-in encoder…"

    def __init__(
        self,
        frame_paths,
        first_frame,
        fps,
        width,
        height,
        output_path,
        audio_path=None,
        burnin_slots=None,
    ):
        if not frame_paths:
            raise BlenderEncodeError("There are no frames to encode.")
        self.frame_paths = list(frame_paths)
        self.first_frame = int(first_frame)
        self.fps = float(fps)
        self.width = int(width)
        self.height = int(height)
        self.output_path = output_path
        self.audio_path = audio_path
        self.burnin_slots = burnin_slots
        self.progress = 0.0
        self._polls = 0
        self._cancelled = False

    def start(self):
        pass

    def poll(self):
        if self._cancelled:
            raise BlenderEncodeError("Encoding was cancelled.")
        self._polls += 1
        if self._polls == 1:
            # Hand back to the UI once first, so the status already says
            # "Encoding…" while Blender is busy with the blocking render.
            return None
        self._encode()
        self.progress = 1.0
        return True

    def cancel(self):
        self._cancelled = True

    # -- the encode ----------------------------------------------------------

    def _encode(self):
        fonts_before = set(bpy.data.fonts)
        scene = bpy.data.scenes.new(_SCENE_NAME)
        try:
            self._setup_output(scene)
            self._setup_strips(scene)
            try:
                result = bpy.ops.render.render(animation=True, scene=scene.name)
            except RuntimeError as exc:
                raise BlenderEncodeError(f"Blender could not encode the video: {exc}") from exc
            if result != {"FINISHED"} or not os.path.isfile(self.output_path):
                raise BlenderEncodeError("Blender did not write the video file.")
        finally:
            bpy.data.scenes.remove(scene)
            for font in set(bpy.data.fonts) - fonts_before:
                bpy.data.fonts.remove(font)

    def _setup_output(self, scene):
        render = scene.render
        # H.264 in yuv420p needs even dimensions; drop at most one pixel,
        # like the external encoder does.
        self._out_w = self.width - self.width % 2
        self._out_h = self.height - self.height % 2
        render.resolution_x = self._out_w
        render.resolution_y = self._out_h
        render.resolution_percentage = 100
        render.pixel_aspect_x = render.pixel_aspect_y = 1.0
        render.fps, render.fps_base = _fps_and_base(self.fps)
        scene.frame_start = self.first_frame
        scene.frame_end = self.first_frame + len(self.frame_paths) - 1

        render.use_sequencer = True
        render.use_compositing = False
        render.use_stamp = False
        render.use_file_extension = False
        render.filepath = self.output_path

        # Pass-through color management: frames are already display-referred.
        try:
            scene.display_settings.display_device = "sRGB"
        except TypeError:
            pass
        view = scene.view_settings
        view.view_transform = "Standard"
        view.look = "None"
        view.exposure = 0.0
        view.gamma = 1.0
        view.use_curve_mapping = False
        scene.sequencer_colorspace_settings.name = "sRGB"

        settings = render.image_settings
        if hasattr(settings, "media_type"):  # Blender 5.x
            settings.media_type = "VIDEO"
        settings.file_format = "FFMPEG"
        settings.color_mode = "RGB"
        ffmpeg = render.ffmpeg
        ffmpeg.format = "MPEG4"
        ffmpeg.codec = "H264"
        ffmpeg.constant_rate_factor = "PERC_LOSSLESS"
        ffmpeg.ffmpeg_preset = "GOOD"
        if self.audio_path:
            ffmpeg.audio_codec = "AAC"
            ffmpeg.audio_bitrate = 192
            ffmpeg.audio_channels = "STEREO"
            ffmpeg.audio_mixrate = 48000
        else:
            ffmpeg.audio_codec = "NONE"

    def _setup_strips(self, scene):
        strips = scene.sequence_editor_create().strips
        first = self.frame_paths[0]
        frames = strips.new_image(
            "frames", first, _CH_FRAMES, self.first_frame, fit_method="ORIGINAL"
        )
        for path in self.frame_paths[1:]:
            frames.elements.append(os.path.basename(path))
        frames.colorspace_settings.name = "sRGB"

        if self.audio_path:
            strips.new_sound("audio", self.audio_path, _CH_AUDIO, self.first_frame)

        if self.burnin_slots:
            self._setup_burnins(strips)

    def _setup_burnins(self, strips):
        count = len(self.frame_paths)
        w, h = self._out_w, self._out_h
        bar, size, margin = capture_burnins.bar_metrics(h)

        bar_rgba = parse_color(capture_burnins.BAR_COLOR, (0.0, 0.0, 0.0, 0.6))
        bar_strip = strips.new_effect(
            "burnin_bar", "COLOR", _CH_BAR, frame_start=self.first_frame, length=count
        )
        bar_strip.color = bar_rgba[:3]
        bar_strip.blend_type = "ALPHA_OVER"
        bar_strip.blend_alpha = bar_rgba[3]
        if hasattr(bar_strip, "height"):
            # Blender 5.2+: color strips have their own pixel size, centered
            # in the frame; size it to the bar and move it to the bottom.
            bar_strip.width = w
            bar_strip.height = bar
            bar_strip.transform.offset_y = -(h - bar) / 2.0
        else:
            # Older: the color strip fills the frame; crop away the top.
            bar_strip.crop.max_y = h - bar

        text_rgba = parse_color(capture_burnins.TEXT_COLOR, (1.0, 1.0, 1.0, 1.0))
        font_path = capture_burnins.font_file()
        font = bpy.data.fonts.load(font_path, check_existing=True) if font_path else None
        location_x = {"left": margin / w, "center": 0.5, "right": 1.0 - margin / w}
        location_y = (bar / 2.0) / h

        for slot, channel in _CH_TEXT.items():
            text = (self.burnin_slots.get(slot) or "").strip()
            if not text:
                continue
            if "{frame}" in text:
                # The frame number changes every frame: one 1-frame strip each.
                runs = [
                    (self.first_frame + i, 1, text.replace("{frame}", str(self.first_frame + i)))
                    for i in range(count)
                ]
            else:
                runs = [(self.first_frame, count, text)]
            for start, length, content in runs:
                strip = strips.new_effect(
                    f"burnin_{slot}", "TEXT", channel, frame_start=start, length=length
                )
                strip.text = content
                strip.font_size = size
                strip.color = text_rgba
                strip.location = (location_x[slot], location_y)
                strip.anchor_x = slot.upper()
                strip.anchor_y = "CENTER"
                strip.alignment_x = slot.upper()
                strip.use_shadow = False
                strip.use_box = False
                if font is not None:
                    strip.font = font
                strip.blend_type = "ALPHA_OVER"
