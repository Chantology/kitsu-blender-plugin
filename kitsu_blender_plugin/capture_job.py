"""The Publish Capture pipeline as a step-by-step job the host UI drives.

Host-agnostic (no DCC imports) and meant to be copied unchanged into every
DCC plugin. A DCC's renderer has to run on its main/UI thread, so instead
of one long blocking call this is a state machine: the host calls
`tick()` from its own event loop (a Blender modal timer, a Qt QTimer, a
Cinema 4D timer, ...) and each tick does one small piece of work — one
frame, one poll of the encoder, one poll of the upload thread — so the
UI keeps redrawing, shows `stage_text`/`progress`, and can `cancel()`.

Stages:  render frames -> mix audio -> encode -> replace old Kitsu
preview(s) -> upload -> done

The old Kitsu preview is only removed *after* the new video encoded
successfully, and the existing local file is only replaced at that
point too (ffmpeg writes to a temp file first), so a failed or cancelled
capture never destroys the previous version.

The host passes an adapter with:
    begin()                       enter capture mode (temporary settings)
    end()                         leave it again; always called, once
    render_frame(frame, path)     write one PNG of scene frame `frame`
    mixdown_audio(path, a, b)     write a WAV of frames a..b; return False
                                  when the scene has no audio
    audio_ready(path)             optional: True once a mixdown that runs
                                  in the background has finished
    make_encoder(...)             optional: the DCC's own video encoder,
                                  used when no ffmpeg was found (`ffmpeg`
                                  is None). Gets keyword arguments
                                  frame_paths, first_frame, fps, width,
                                  height, output_path, audio_path and
                                  burnin_slots (None, or the dict from
                                  capture_burnins.build_burnin_text) and
                                  returns an object with start(), poll(),
                                  cancel() and progress like
                                  ffmpeg_encode.Encoder.
"""

import datetime
import os
import shutil
import tempfile
import threading
import time

from . import capture_burnins, ffmpeg_encode

# Budget per tick for rendering frames before handing control back to the
# UI, in seconds. Several fast frames go per tick; a slow frame still
# returns after itself.
_RENDER_TICK_BUDGET = 0.1

# How long a background audio mixdown may take before giving up, seconds.
_AUDIO_TIMEOUT = 120.0

# Share of the progress bar each stage covers (render dominates).
_WEIGHTS = (("render", 0.75), ("audio", 0.03), ("encode", 0.14), ("kitsu", 0.08))


class CaptureSpec:
    """Everything one capture needs, decided before it starts."""

    def __init__(
        self,
        output_path,
        first_frame,
        last_frame,
        fps,
        width,
        height,
        burnins=False,
        burnin_context=None,
        include_audio=True,
    ):
        self.output_path = output_path
        self.first_frame = int(first_frame)
        self.last_frame = int(last_frame)
        self.fps = float(fps)
        self.width = int(width)
        self.height = int(height)
        self.burnins = burnins
        self.burnin_context = burnin_context or {}
        self.include_audio = include_audio

    @property
    def frame_count(self):
        return self.last_frame - self.first_frame + 1


class KitsuPublish:
    """Where and how the finished video goes to Kitsu. `replace` holds the
    preview-file dicts to delete before uploading (the artist confirmed
    overwriting them)."""

    def __init__(self, session, task, status, comment, revision, replace=()):
        self.session = session
        self.task = task
        self.status = status
        self.comment = comment
        self.revision = revision
        self.replace = list(replace)


class CaptureJob:
    """`ffmpeg` is the ffmpeg executable, or None to encode with the
    host's own `make_encoder` instead."""

    def __init__(self, host, spec, ffmpeg, publish=None):
        if ffmpeg is None and not hasattr(host, "make_encoder"):
            raise ValueError("No ffmpeg given and the host has no built-in encoder.")
        self.host = host
        self.spec = spec
        self.ffmpeg = ffmpeg
        self.publish = publish

        self.stage = "pending"  # pending|render|audio|encode|kitsu|done|failed|cancelled
        self.stage_text = "Starting…"
        self.progress = 0.0
        self.error = None
        self.warnings = []
        self.uploaded = False

        self._temp_dir = None
        self._next_index = 0
        self._audio_path = None
        self._audio_started = False
        self._audio_deadline = 0.0
        self._encoder = None
        self._temp_output = None
        self._kitsu_thread = None
        self._kitsu_result = None
        self._kitsu_stage = ""
        self._host_active = False

    # -- public --------------------------------------------------------------

    @property
    def finished(self):
        return self.stage in ("done", "failed", "cancelled")

    def cancel(self):
        """Stop as soon as possible. Once the upload has started it can't
        be pulled back, so cancelling then is ignored."""
        if self.finished or self.stage == "kitsu":
            return
        if self._encoder is not None:
            self._encoder.cancel()
        self._finish("cancelled", "Capture cancelled.")

    def abort(self, message):
        """Stop at once as failed, from any stage — for the host when its
        own driving loop breaks. An upload already in flight can't be
        pulled back and may still land on Kitsu."""
        if self.finished:
            return
        if self._encoder is not None:
            self._encoder.cancel()
        self._finish("failed", message)

    def tick(self):
        """Do the next small piece of work. Returns True while running."""
        if self.finished:
            return False
        try:
            getattr(self, f"_tick_{self.stage}")()
        except Exception as exc:  # noqa: BLE001 - surfaced via self.error
            self._finish("failed", str(exc) or exc.__class__.__name__)
        return not self.finished

    # -- stages --------------------------------------------------------------

    def _tick_pending(self):
        self._temp_dir = tempfile.mkdtemp(prefix="kitsu_capture_")
        self.host.begin()
        self._host_active = True
        self.stage = "render"
        self._update_render_text()

    def _tick_render(self):
        deadline = time.monotonic() + _RENDER_TICK_BUDGET
        total = self.spec.frame_count
        while self._next_index < total:
            frame = self.spec.first_frame + self._next_index
            self.host.render_frame(frame, self._frame_path(self._next_index))
            self._next_index += 1
            self._set_progress("render", self._next_index / total)
            if time.monotonic() >= deadline:
                break
        self._update_render_text()
        if self._next_index >= total:
            self._leave_host()
            self.stage = "audio"
            self.stage_text = "Mixing audio…"

    def _tick_audio(self):
        if self._audio_path is None and self.spec.include_audio and not self._audio_started:
            self._audio_started = True
            path = os.path.join(self._temp_dir, "audio.wav")
            if self.host.mixdown_audio(path, self.spec.first_frame, self.spec.last_frame):
                self._audio_path = path
                self._audio_deadline = time.monotonic() + _AUDIO_TIMEOUT
        # Some hosts write the mixdown in the background (Blender does), so
        # wait for the host to report the file complete before encoding.
        if self._audio_path is not None and hasattr(self.host, "audio_ready"):
            if not self.host.audio_ready(self._audio_path):
                if time.monotonic() > self._audio_deadline:
                    raise RuntimeError("Mixing the scene's audio did not finish in time.")
                return
        self._set_progress("audio", 1.0)
        self._start_encode()

    def _start_encode(self):
        out_dir = os.path.dirname(self.spec.output_path)
        os.makedirs(out_dir, exist_ok=True)
        base, ext = os.path.splitext(self.spec.output_path)
        self._temp_output = f"{base}.encoding{ext}"

        if self.ffmpeg is None:
            self._encoder = self.host.make_encoder(
                frame_paths=[self._frame_path(i) for i in range(self.spec.frame_count)],
                first_frame=self.spec.first_frame,
                fps=self.spec.fps,
                width=self.spec.width,
                height=self.spec.height,
                output_path=self._temp_output,
                audio_path=self._audio_path,
                burnin_slots=self._burnin_slots() if self.spec.burnins else None,
            )
            self._encoder.start()
            self.stage = "encode"
            self.stage_text = getattr(self._encoder, "stage_text", "Encoding video…")
            return

        extra_filters = []
        if self.spec.burnins:
            extra_filters = self._burnin_filters()

        command = ffmpeg_encode.build_command(
            self.ffmpeg,
            os.path.join(self._temp_dir, "frame.%06d.png"),
            self.spec.fps,
            self._temp_output,
            start_number=0,
            audio_path=self._audio_path,
            extra_filters=extra_filters,
            video_codec=ffmpeg_encode.video_encoder(self.ffmpeg),
        )
        self._encoder = ffmpeg_encode.Encoder(command, self.spec.frame_count)
        self._encoder.start()
        self.stage = "encode"
        self.stage_text = "Encoding video…"

    def _tick_encode(self):
        done = self._encoder.poll()
        self._set_progress("encode", self._encoder.progress)
        if not done:
            return
        os.replace(self._temp_output, self.spec.output_path)
        self._temp_output = None
        self._cleanup_temp()

        if self.publish is None:
            self._finish("done", f"Saved {os.path.basename(self.spec.output_path)}")
            return
        self.stage = "kitsu"
        self._kitsu_stage = "Removing old preview…" if self.publish.replace else "Uploading to Kitsu…"
        self.stage_text = self._kitsu_stage
        self._kitsu_thread = threading.Thread(target=self._kitsu_work, daemon=True)
        self._kitsu_thread.start()

    def _tick_kitsu(self):
        self.stage_text = self._kitsu_stage
        if self._kitsu_thread.is_alive():
            return
        status, payload = self._kitsu_result
        if status == "error":
            raise RuntimeError(
                f"The video was saved to {self.spec.output_path} but could not "
                f"be uploaded to Kitsu: {payload}"
            )
        self.uploaded = True
        self._set_progress("kitsu", 1.0)
        self._finish("done", f"Published {os.path.basename(self.spec.output_path)}")

    def _kitsu_work(self):
        """Background thread: network only, never touches the host."""
        publish = self.publish
        try:
            for preview in publish.replace:
                try:
                    publish.session.remove_preview(preview)
                except Exception as exc:  # noqa: BLE001 - reported, upload goes on
                    self.warnings.append(
                        f"Could not remove the old Kitsu preview (revision "
                        f"{preview.get('revision')}): {exc}"
                    )
            self._kitsu_stage = "Uploading to Kitsu…"
            publish.session.publish_preview(
                publish.task,
                publish.status,
                comment=publish.comment,
                preview_file_path=self.spec.output_path,
                revision=publish.revision,
            )
        except Exception as exc:  # noqa: BLE001 - forwarded to the main thread
            self._kitsu_result = ("error", exc)
        else:
            self._kitsu_result = ("ok", None)

    # -- helpers -------------------------------------------------------------

    def _frame_path(self, index):
        return os.path.join(self._temp_dir, f"frame.{index:06d}.png")

    def _update_render_text(self):
        total = self.spec.frame_count
        shown = min(self._next_index + 1, total)
        frame = self.spec.first_frame + shown - 1
        self.stage_text = f"Rendering frame {frame} ({shown} / {total})"

    def _set_progress(self, stage, fraction):
        done = 0.0
        for name, weight in _WEIGHTS:
            if name == stage:
                self.progress = done + weight * max(0.0, min(1.0, fraction))
                return
            done += weight

    def _burnin_slots(self):
        ctx = dict(self.spec.burnin_context)
        ctx.setdefault("extension", os.path.splitext(self.spec.output_path)[1])
        ctx.setdefault("first_frame", self.spec.first_frame)
        ctx.setdefault("last_frame", self.spec.last_frame)
        ctx.setdefault("fps", self.spec.fps)
        ctx.setdefault("date", datetime.date.today().isoformat())
        return capture_burnins.build_burnin_text(ctx) or {}

    def _burnin_filters(self):
        slots = self._burnin_slots()

        font = capture_burnins.font_file()
        if not font:
            self.warnings.append("No font found for burn-ins, so they were left out.")
            return []

        def write_text_file(slot, text):
            path = os.path.join(self._temp_dir, f"burnin_{slot}.txt")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(text)
            return path

        # Burn-ins are drawn after the even-size scale, so use those sizes.
        width = self.spec.width - self.spec.width % 2
        height = self.spec.height - self.spec.height % 2
        return ffmpeg_encode.burnin_filters(
            width,
            height,
            slots,
            font,
            self.spec.first_frame,
            write_text_file,
            capture_burnins.bar_metrics(height),
            (capture_burnins.BAR_COLOR, capture_burnins.TEXT_COLOR),
        )

    def _leave_host(self):
        if self._host_active:
            self._host_active = False
            self.host.end()

    def _cleanup_temp(self):
        if self._temp_dir:
            shutil.rmtree(self._temp_dir, ignore_errors=True)
            self._temp_dir = None

    def _finish(self, stage, text):
        try:
            self._leave_host()
        except Exception as exc:  # noqa: BLE001 - don't mask the real outcome
            self.warnings.append(f"Could not restore scene settings: {exc}")
        if self._temp_output and os.path.exists(self._temp_output):
            try:
                os.remove(self._temp_output)
            except OSError:
                pass
        self._cleanup_temp()
        self.stage = stage
        if stage == "failed":
            self.error = text
        if stage == "done":
            self.progress = 1.0
        self.stage_text = text
