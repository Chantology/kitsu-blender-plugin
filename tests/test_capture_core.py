"""Tests for the host-agnostic Publish Capture core (capture_burnins,
ffmpeg_encode, capture_job). Plain Python: no Blender, no ffmpeg, no Kitsu.

    python -m unittest discover -s kitsu-blender-plugin/tests

The add-on package's __init__ imports bpy, so the core modules are loaded
through a stand-in package pointing at the same folder instead.
"""

import importlib
import os
import shutil
import sys
import tempfile
import types
import unittest

_PLUGIN_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "kitsu_blender_plugin")
_PKG = "capture_core_under_test"
if _PKG not in sys.modules:
    package = types.ModuleType(_PKG)
    package.__path__ = [_PLUGIN_DIR]
    sys.modules[_PKG] = package

capture_burnins = importlib.import_module(f"{_PKG}.capture_burnins")
ffmpeg_encode = importlib.import_module(f"{_PKG}.ffmpeg_encode")
capture_job = importlib.import_module(f"{_PKG}.capture_job")


class BuildCommandTests(unittest.TestCase):
    def test_video_only(self):
        cmd = ffmpeg_encode.build_command("ffmpeg", "/t/frame.%06d.png", 24, "/o/out.mp4")
        self.assertEqual(cmd.count("-i"), 1)
        self.assertIn("libx264", cmd)
        self.assertEqual(cmd[cmd.index("-pix_fmt") + 1], "yuv420p")
        self.assertEqual(cmd[cmd.index("-start_number") + 1], "0")
        self.assertEqual(cmd[cmd.index("-framerate") + 1], "24")
        self.assertIn("+faststart", cmd)
        self.assertNotIn("-shortest", cmd)
        self.assertEqual(cmd[-1], "/o/out.mp4")
        self.assertTrue(cmd[cmd.index("-vf") + 1].startswith("scale=trunc(iw/2)*2:trunc(ih/2)*2"))

    def test_fractional_fps(self):
        cmd = ffmpeg_encode.build_command("ffmpeg", "p", 23.976, "o.mp4")
        self.assertEqual(cmd[cmd.index("-framerate") + 1], "23.976")

    def test_with_audio(self):
        cmd = ffmpeg_encode.build_command("ffmpeg", "p", 25, "o.mp4", audio_path="/t/a.wav")
        self.assertEqual(cmd.count("-i"), 2)
        self.assertIn("1:a:0", cmd)
        self.assertEqual(cmd[cmd.index("-c:a") + 1], "aac")
        self.assertIn("-shortest", cmd)

    def test_extra_filters_follow_scale(self):
        cmd = ffmpeg_encode.build_command("ffmpeg", "p", 25, "o.mp4", extra_filters=["drawbox=a", "drawtext=b"])
        self.assertEqual(
            cmd[cmd.index("-vf") + 1], "scale=trunc(iw/2)*2:trunc(ih/2)*2,drawbox=a,drawtext=b"
        )


class BurninTests(unittest.TestCase):
    def test_escape_windows_path(self):
        self.assertEqual(
            ffmpeg_encode.escape_filter_path(r"C:\Windows\Fonts\arial.ttf"),
            r"'C\:/Windows/Fonts/arial.ttf'",
        )

    def test_escape_quote(self):
        self.assertEqual(ffmpeg_encode.escape_filter_path("/a/it's.txt"), "'/a/it'\\''s.txt'")

    def test_plain_text_not_expanded(self):
        self.assertEqual(ffmpeg_encode.expand_burnin_text("Show_100%_v003", 1001), ("Show_100%_v003", False))

    def test_frame_token(self):
        text, expand = ffmpeg_encode.expand_burnin_text("50% {frame}", 1001)
        self.assertTrue(expand)
        self.assertEqual(text, "50\\% %{eif:n+1001:d}")

    def test_filters(self):
        written = {}

        def write(slot, text):
            written[slot] = text
            return f"/t/{slot}.txt"

        filters = ffmpeg_encode.burnin_filters(
            1920, 1080, {"left": "Name_v003", "center": "", "right": "{frame}"},
            "/f/font.ttf", 1001, write, (48, 29, 24), ("black@0.6", "white"),
        )
        self.assertEqual(len(filters), 3)  # bar + left + right, empty center skipped
        self.assertIn("y=1032", filters[0])
        self.assertIn("w=1920", filters[0])
        self.assertIn("expansion=none", filters[1])
        self.assertIn("x=24", filters[1])
        self.assertIn("expansion=normal", filters[2])
        self.assertIn("x=w-text_w-24", filters[2])
        self.assertEqual(written, {"left": "Name_v003", "right": "%{eif:n+1001:d}"})

    def test_default_template_is_filename(self):
        self.assertEqual(capture_burnins.build_burnin_text({"filename": "A_v001"}), {"left": "A_v001"})
        self.assertEqual(
            capture_burnins.build_burnin_text({"filename": "A_v001", "extension": ".mp4", "last_frame": 1100}),
            {"left": "A_v001.mp4", "right": "{frame} / 1100"},
        )

    def test_bar_metrics_scale(self):
        bar, size, margin = capture_burnins.bar_metrics(1080)
        self.assertEqual(bar, 49)
        self.assertTrue(0 < size < bar and margin > 0)
        self.assertEqual(capture_burnins.bar_metrics(100)[0], capture_burnins.BAR_MIN_HEIGHT)


class FindFFmpegTests(unittest.TestCase):
    def test_missing_preference_path(self):
        # An explicitly set but broken path is an error, not "not found".
        with self.assertRaises(ffmpeg_encode.FFmpegError) as caught:
            ffmpeg_encode.find_ffmpeg(os.path.join(tempfile.gettempdir(), "no_such_ffmpeg.exe"))
        self.assertNotIsInstance(caught.exception, ffmpeg_encode.FFmpegNotFound)

    def test_nothing_installed_is_not_found(self):
        real_which = ffmpeg_encode.shutil.which
        ffmpeg_encode.shutil.which = lambda name: None
        try:
            with self.assertRaises(ffmpeg_encode.FFmpegNotFound):
                ffmpeg_encode.find_ffmpeg("")
        finally:
            ffmpeg_encode.shutil.which = real_which

    def test_fallback_used_when_not_on_path(self):
        fallback = os.path.join(tempfile.mkdtemp(), "hffmpeg.exe")
        open(fallback, "w").close()
        real_which, real_verify = ffmpeg_encode.shutil.which, ffmpeg_encode._verify
        ffmpeg_encode.shutil.which = lambda name: None
        ffmpeg_encode._verify = lambda exe: ("", "libopenh264")
        try:
            self.assertEqual(ffmpeg_encode.find_ffmpeg("", fallbacks=[fallback]), fallback)
            self.assertEqual(ffmpeg_encode.video_encoder(fallback), "libopenh264")
        finally:
            ffmpeg_encode.shutil.which, ffmpeg_encode._verify = real_which, real_verify
            ffmpeg_encode._verified.pop(fallback, None)

    def test_openh264_command_uses_bitrate(self):
        command = ffmpeg_encode.build_command("ffmpeg", "f.%06d.png", 24, "out.mp4", video_codec="libopenh264")
        self.assertIn("libopenh264", command)
        self.assertIn("-b:v", command)
        self.assertNotIn("-crf", command)
        self.assertIn("libx264", ffmpeg_encode.build_command("ffmpeg", "f.%06d.png", 24, "out.mp4"))


# ---------------------------------------------------------------------------
# capture_job with fakes
# ---------------------------------------------------------------------------


class FakeHost:
    def __init__(self, fail_at=None, audio=False, audio_polls=0):
        self.calls = []
        self.fail_at = fail_at
        self.audio = audio
        self.audio_polls = audio_polls

    def begin(self):
        self.calls.append("begin")

    def end(self):
        self.calls.append("end")

    def render_frame(self, frame, path):
        if frame == self.fail_at:
            raise RuntimeError(f"boom at {frame}")
        with open(path, "wb") as handle:
            handle.write(b"png")
        self.calls.append(frame)

    def mixdown_audio(self, path, first, last):
        self.calls.append(("mixdown", first, last))
        if not self.audio:
            return False
        open(path, "wb").close()
        return True

    def audio_ready(self, path):
        self.audio_polls -= 1
        return self.audio_polls < 0


class FakeEncoder:
    instances = []

    def __init__(self, command, frame_count):
        self.command = command
        self.progress = 0.0
        self.cancelled = False
        FakeEncoder.instances.append(self)

    def start(self):
        pass

    def poll(self):
        with open(self.command[-1], "wb") as handle:
            handle.write(b"new video")
        self.progress = 1.0
        return True

    def cancel(self):
        self.cancelled = True


class BuiltinEncoder:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.progress = 0.0

    def start(self):
        pass

    def poll(self):
        with open(self.kwargs["output_path"], "wb") as handle:
            handle.write(b"blender video")
        self.progress = 1.0
        return True

    def cancel(self):
        pass


class BuiltinHost(FakeHost):
    """A host with its own encoder, like Blender."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.encoders = []

    def make_encoder(self, **kwargs):
        encoder = BuiltinEncoder(**kwargs)
        self.encoders.append(encoder)
        return encoder


class FakeSession:
    def __init__(self, fail_upload=False, fail_remove=False):
        self.calls = []
        self.fail_upload = fail_upload
        self.fail_remove = fail_remove

    def remove_preview(self, preview):
        self.calls.append(("remove", preview["id"]))
        if self.fail_remove:
            raise RuntimeError("forbidden")

    def publish_preview(self, task, status, comment="", preview_file_path=None, revision=None):
        self.calls.append(("publish", preview_file_path, revision, comment))
        if self.fail_upload:
            raise RuntimeError("network down")


class CaptureJobTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="capture_job_test_")
        self.output = os.path.join(self.tmp, "capture", "Show_sh010_v003_JDoe.mp4")
        FakeEncoder.instances = []
        self._real_encoder = ffmpeg_encode.Encoder
        ffmpeg_encode.Encoder = FakeEncoder

    def tearDown(self):
        ffmpeg_encode.Encoder = self._real_encoder
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _job(self, host, session=None, replace=(), frames=(1001, 1005), ffmpeg="ffmpeg", **spec_kwargs):
        spec = capture_job.CaptureSpec(self.output, frames[0], frames[1], 24, 1920, 1080, **spec_kwargs)
        publish = None
        if session is not None:
            publish = capture_job.KitsuPublish(session, {"id": "t"}, {"id": "s"}, "hi", 3, replace)
        return capture_job.CaptureJob(host, spec, ffmpeg, publish)

    def _run(self, job, limit=1000):
        for _ in range(limit):
            if not job.tick():
                break
            if job.stage == "kitsu":
                job._kitsu_thread.join(5)
        return job

    def test_full_run_replaces_old_preview_then_uploads(self):
        host, session = FakeHost(), FakeSession()
        job = self._run(self._job(host, session, replace=[{"id": "old", "revision": 3}]))
        self.assertEqual(job.stage, "done", job.error)
        self.assertEqual(host.calls[:7], ["begin", 1001, 1002, 1003, 1004, 1005, "end"])
        self.assertEqual(session.calls, [("remove", "old"), ("publish", self.output, 3, "hi")])
        self.assertTrue(job.uploaded)
        self.assertEqual(job.progress, 1.0)
        with open(self.output, "rb") as handle:
            self.assertEqual(handle.read(), b"new video")
        self.assertIsNone(job._temp_dir)

    def test_existing_file_survives_failed_render(self):
        os.makedirs(os.path.dirname(self.output))
        with open(self.output, "wb") as handle:
            handle.write(b"old video")
        host = FakeHost(fail_at=1003)
        job = self._run(self._job(host, FakeSession()))
        self.assertEqual(job.stage, "failed")
        self.assertIn("boom at 1003", job.error)
        self.assertEqual(host.calls[-1], "end")
        with open(self.output, "rb") as handle:
            self.assertEqual(handle.read(), b"old video")

    def test_cancel_during_render(self):
        host, session = FakeHost(), FakeSession()
        job = self._job(host, session, frames=(1, 500))
        job.tick()  # begin
        job.tick()  # some frames
        job.cancel()
        self.assertEqual(job.stage, "cancelled")
        self.assertEqual(host.calls[-1], "end")
        self.assertEqual(session.calls, [])
        self.assertFalse(job.tick())

    def test_abort_finishes_as_failed_and_restores_host(self):
        host = FakeHost()
        job = self._job(host, FakeSession(), frames=(1, 500))
        job.tick()
        job.tick()
        job.abort("loop broke")
        self.assertEqual(job.stage, "failed")
        self.assertEqual(job.error, "loop broke")
        self.assertEqual(host.calls[-1], "end")
        self.assertIsNone(job._temp_dir)
        job.abort("again")  # no-op once finished
        self.assertEqual(job.error, "loop broke")

    def test_upload_failure_keeps_file_and_says_so(self):
        job = self._run(self._job(FakeHost(), FakeSession(fail_upload=True)))
        self.assertEqual(job.stage, "failed")
        self.assertIn(self.output, job.error)
        self.assertTrue(os.path.exists(self.output))

    def test_remove_failure_is_a_warning(self):
        session = FakeSession(fail_remove=True)
        job = self._run(self._job(FakeHost(), session, replace=[{"id": "old", "revision": 3}]))
        self.assertEqual(job.stage, "done")
        self.assertEqual(len(job.warnings), 1)
        self.assertEqual(session.calls[-1][0], "publish")

    def test_audio_waits_until_ready_and_is_muxed(self):
        host = FakeHost(audio=True, audio_polls=3)
        job = self._run(self._job(host))
        self.assertEqual(job.stage, "done", job.error)
        self.assertIn(("mixdown", 1001, 1005), host.calls)
        command = FakeEncoder.instances[0].command
        self.assertEqual(command.count("-i"), 2)

    def test_no_audio_in_scene(self):
        job = self._run(self._job(FakeHost(audio=False)))
        self.assertEqual(job.stage, "done")
        self.assertEqual(FakeEncoder.instances[0].command.count("-i"), 1)

    def test_burnins_add_filters(self):
        job = self._run(self._job(FakeHost(), burnins=True, burnin_context={"filename": "Show_v003"}))
        self.assertEqual(job.stage, "done", job.error)
        vf = FakeEncoder.instances[0].command[FakeEncoder.instances[0].command.index("-vf") + 1]
        if capture_burnins.font_file():
            self.assertIn("drawbox", vf)
            self.assertIn("drawtext", vf)
        else:
            self.assertEqual(len(job.warnings), 1)

    def test_without_ffmpeg_uses_host_encoder(self):
        host, session = BuiltinHost(audio=True), FakeSession()
        job = self._run(
            self._job(host, session, ffmpeg=None, burnins=True, burnin_context={"filename": "Show_v003"})
        )
        self.assertEqual(job.stage, "done", job.error)
        self.assertEqual(FakeEncoder.instances, [])
        kwargs = host.encoders[0].kwargs
        self.assertEqual(len(kwargs["frame_paths"]), 5)
        self.assertEqual(kwargs["first_frame"], 1001)
        self.assertTrue(kwargs["audio_path"].endswith("audio.wav"))
        self.assertEqual(kwargs["burnin_slots"], {"left": "Show_v003.mp4", "right": "{frame} / 1005"})
        self.assertTrue(kwargs["output_path"].endswith(".encoding.mp4"))
        with open(self.output, "rb") as handle:
            self.assertEqual(handle.read(), b"blender video")
        self.assertEqual(session.calls[-1][0], "publish")

    def test_host_encoder_gets_no_burnins_when_off(self):
        host = BuiltinHost()
        self._run(self._job(host, ffmpeg=None))
        self.assertIsNone(host.encoders[0].kwargs["burnin_slots"])

    def test_without_ffmpeg_needs_a_host_encoder(self):
        with self.assertRaises(ValueError):
            self._job(FakeHost(), ffmpeg=None)

    def test_progress_is_monotonic(self):
        job = self._job(FakeHost(), FakeSession(), frames=(1, 40))
        seen = []
        for _ in range(1000):
            running = job.tick()
            seen.append(job.progress)
            if not running:
                break
            if job.stage == "kitsu":
                job._kitsu_thread.join(5)
        self.assertEqual(seen, sorted(seen))
        self.assertEqual(seen[-1], 1.0)


if __name__ == "__main__":
    unittest.main()
