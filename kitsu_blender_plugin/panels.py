"""bpy.types.Panel classes: the "Kitsu" tab in the 3D Viewport sidebar (N).

Direct replacement for the Maya/Houdini/Krita ports' Qt dock — Blender has
no bundled Qt, so this is a native rebuild with the same four sections
(Connection/Task/Feedback/Publish), not a line-for-line port of panel.py's
widget code. Each section is an ordinary Panel (`bl_order` controls
stacking); Blender's own click-to-collapse header behavior replaces
collapsible_section.py without any extra code.
"""

import os

import bpy

from . import properties, state, thumbnails
from .preferences import get_preferences


class KITSU_PT_base:
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Kitsu"


# template_icon's scale is in UI-icon units (~16px per unit at ui_scale
# 1.0), not pixels -- 5.0 approximates the other ports' 80px avatar/project
# thumbnail. row.label(icon_value=...) draws at a single fixed icon-sized
# slot, which is why both were much smaller than the other DCCs' ports.
_THUMBNAIL_SCALE = 5.0


def _draw_status(layout):
    if not state.runtime.status_message:
        return
    box = layout.box()
    box.alert = state.runtime.status_is_error
    icon = "ERROR" if state.runtime.status_is_error else "INFO"
    box.label(text=state.runtime.status_message, icon=icon)


def _status_name_for_task(task):
    status_id = task.get("task_status_id")
    for status in state.runtime.task_statuses:
        if status.get("id") == status_id:
            return status.get("name")
    return None


def _format_date(value):
    """Zou returns due_date as a full ISO datetime string
    ("2026-07-21T00:00:00") even though it's really just a date (Kitsu
    tasks don't have a time-of-day component) — show only the date part,
    matching the plain "YYYY-MM-DD" format used everywhere else in this
    addon (e.g. the timesheet's date parameter)."""
    if not value:
        return None
    return value.split("T", 1)[0]


class KITSU_PT_connection(KITSU_PT_base, bpy.types.Panel):
    bl_idname = "KITSU_PT_connection"
    bl_label = "Connection"
    bl_order = 0

    def draw(self, context):
        layout = self.layout
        prefs = get_preferences(context)
        wm_props = context.window_manager.kitsu

        col = layout.column()
        col.prop(prefs, "server_url")
        col.prop(prefs, "email")
        col.prop(wm_props, "password")
        col.prop(prefs, "project_id")
        col.prop(prefs, "api_token")

        # Only once the server has said this account needs a 2FA code.
        if state.runtime.two_factor_methods:
            box = layout.box()
            box.label(text="Two-Factor Authentication", icon="LOCKED")
            if len(state.runtime.two_factor_methods) > 1:
                box.prop(wm_props, "two_factor_method")
            box.prop(wm_props, "two_factor_code")
            if wm_props.two_factor_method == "email_otp":
                box.operator("kitsu.send_email_code", icon="FILE_REFRESH")
            layout.operator("kitsu.login", text="Verify & Log In", icon="URL")
        else:
            layout.operator("kitsu.login", icon="URL")

        _draw_status(layout)

        if state.runtime.is_logged_in() and state.runtime.current_user:
            icon_id = thumbnails.icon_id("user_avatar")
            if icon_id:
                icon_row = layout.row()
                icon_row.alignment = "CENTER"
                icon_row.template_icon(icon_value=icon_id, scale=_THUMBNAIL_SCALE)
            user = state.runtime.current_user
            name = user.get("full_name") or user.get("email") or ""
            name_row = layout.row()
            name_row.alignment = "CENTER"
            name_row.label(text=f"Welcome, {name}")


class KITSU_PT_task(KITSU_PT_base, bpy.types.Panel):
    bl_idname = "KITSU_PT_task"
    bl_label = "Task"
    bl_order = 1

    @classmethod
    def poll(cls, context):
        return state.runtime.is_logged_in()

    def draw(self, context):
        layout = self.layout

        if state.runtime.project:
            icon_id = thumbnails.icon_id("project_thumbnail")
            if icon_id:
                icon_row = layout.row()
                icon_row.alignment = "CENTER"
                icon_row.template_icon(icon_value=icon_id, scale=_THUMBNAIL_SCALE)
            name_row = layout.row()
            name_row.alignment = "CENTER"
            name_row.label(text=state.runtime.project.get("name", ""))

        buttons = layout.row(align=True)
        buttons.operator("kitsu.detect_task", icon="FILE_REFRESH")
        buttons.operator("kitsu.change_task", icon="PREFERENCES", depress=state.runtime.task_picker_visible)

        # Shown here too (not just in Connection): a failed detection (e.g.
        # a folder structure that doesn't match Kitsu's expected layout)
        # needs to be visible right where the user just clicked, not only
        # in a different section they may not be looking at.
        _draw_status(layout)

        if state.runtime.task_picker_visible:
            self._draw_task_picker(context, layout)

        task = state.runtime.task
        if task is None:
            layout.label(text="No task detected.")
            return

        breadcrumb = " / ".join(state.runtime.task_breadcrumb)
        if state.runtime.task_manual:
            breadcrumb += "  (set manually)"
        layout.label(text=breadcrumb)

        status_name = _status_name_for_task(task)
        if status_name:
            layout.label(text=f"Status: {status_name}")
        due_date = _format_date(task.get("due_date"))
        layout.label(text=f"Due: {due_date or 'Not set'}")

        self._draw_timesheet(context, layout)

    def _draw_task_picker(self, context, layout):
        """Episode -> Sequence -> Shot -> Task Type dropdowns, shown when
        detection can't resolve the task (e.g. a TV-show file with no
        episode folder on disk, or a "modeling_blender" task-type folder
        that's really a "Modeling" task) or via Change Task. The shot rows
        only appear for shot-context files, the episode row only for
        projects that have episodes."""
        wm_props = context.window_manager.kitsu
        box = layout.box()
        box.label(text=state.runtime.task_picker_hint, icon="QUESTION")

        is_shot = state.runtime.picker_context == "shot"
        project_id = (state.runtime.project or {}).get("id")
        tree = state.runtime.shot_tree if state.runtime.shot_tree_project_id == project_id else None
        if is_shot and tree is None:
            return  # still loading (see operators._open_task_picker)
        if not state.runtime.task_type_options:
            return  # still loading

        col = box.column()
        if is_shot:
            if tree.episodic:
                col.prop(wm_props, "picker_episode")
            col.prop(wm_props, "picker_sequence")
            col.prop(wm_props, "picker_shot")
        task_type_row = col.row()
        # Nothing to resolve a task type against until there's a shot.
        task_type_row.enabled = state.runtime.picker_entity is not None or (
            is_shot and wm_props.picker_shot not in ("", properties.PICKER_NONE)
        )
        task_type_row.prop(wm_props, "picker_task_type")

        box.operator("kitsu.apply_task_pick", icon="CHECKMARK")
        scene = context.scene
        if scene.kitsu_shot_override_id or scene.kitsu_task_type_override_id:
            box.operator("kitsu.reset_task_overrides", icon="LOOP_BACK")

    def _draw_timesheet(self, context, layout):
        wm_props = context.window_manager.kitsu
        box = layout.box()
        # Defensive: this must never be anything but a plain number by the
        # time it reaches here (see kitsu_api.get_time_spent_today), but a
        # raised exception partway through this method would silently cut
        # off the rest of the panel below it (the slider, presets, Log
        # Time), so guard it anyway rather than trust every caller forever.
        # An explicit isinstance check, not `or 0` -- a non-empty list or
        # dict is truthy and would sail straight through `or 0` unchanged.
        logged_minutes = state.runtime.time_logged_today_minutes
        if not isinstance(logged_minutes, (int, float)):
            logged_minutes = 0
        box.label(text=f"Time logged today: {logged_minutes / 60:.1f}h")

        row = box.row()
        row.prop(wm_props, "timesheet_hours", slider=True, text="")

        suffix = " (auto)" if state.runtime.timesheet_auto_advance else ""
        box.label(text=f"Selected: {wm_props.timesheet_hours:.1f}h{suffix}")

        presets = box.row(align=True)
        for hours in (1.0, 4.0, 8.0):
            op = presets.operator("kitsu.set_timesheet_hours", text=f"{int(hours)}h")
            op.hours = hours

        box.operator("kitsu.log_time", icon="CHECKMARK")


CONNECTION_TASK_CLASSES = (
    KITSU_PT_connection,
    KITSU_PT_task,
)


_VIDEO_EXTENSIONS = {"mp4", "mov", "webm", "avi", "mkv"}


def _is_video_preview(preview):
    extension = (preview.get("extension") or "").lower().lstrip(".")
    return extension in _VIDEO_EXTENSIONS


def _format_comment_line(comment):
    prefix_bits = []
    previews = comment.get("previews") or []
    if previews and previews[0].get("revision"):
        prefix_bits.append(f"Revision {previews[0]['revision']}")
    status = comment.get("task_status") or {}
    status_name = status.get("short_name") or status.get("name")
    if status_name:
        prefix_bits.append(status_name.upper())

    person = comment.get("person") or {}
    person_name = person.get("full_name") or person.get("email") or "Someone"
    text = comment.get("text") or ""

    prefix = " - ".join(prefix_bits)
    return f"{prefix} - {person_name}: {text}" if prefix else f"{person_name}: {text}"


def _wrap_to_width(text, max_px, context):
    """Split `text` into lines that fit `max_px` pixels of UI text.

    Blender labels and buttons never wrap; they cut long text with "...".
    So the text is wrapped here, measured with blf at the UI font size,
    which gives one label per line. Line breaks in the text are kept.
    """
    try:
        import blf

        prefs = context.preferences
        points = prefs.ui_styles[0].widget.points
        blf.size(0, points * prefs.system.ui_scale)

        def width(s):
            return blf.dimensions(0, s)[0]

        if width("abc") <= 0:  # blf measures 0 without a GPU (background)
            raise RuntimeError("blf cannot measure text")
    except Exception:  # no blf (background mode) or an odd font setup
        char_px = 7.0 * context.preferences.system.ui_scale

        def width(s):
            return len(s) * char_px

    lines = []
    for paragraph in (text or "").splitlines() or [""]:
        line = ""
        for word in paragraph.split():
            candidate = f"{line} {word}" if line else word
            if line and width(candidate) > max_px:
                lines.append(line)
                line = word
            else:
                line = candidate
            # A single word wider than the panel: break it by characters.
            while width(line) > max_px and len(line) > 1:
                cut = len(line) - 1
                while cut > 1 and width(line[:cut]) > max_px:
                    cut -= 1
                lines.append(line[:cut])
                line = line[cut:]
        lines.append(line)
    return lines


def sync_comment_items(context):
    """Rebuild wm.kitsu.comment_items from state.runtime.comments.

    Call this any time state.runtime.comments is reassigned (task
    (re)detection, the comment poll tick) so the template_list below stays
    in sync with the actual data.
    """
    kitsu = context.window_manager.kitsu
    kitsu.comment_items.clear()
    for comment in state.runtime.comments:
        item = kitsu.comment_items.add()
        item.label = _format_comment_line(comment)


class KITSU_UL_comments(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.row()
        row.alert = index == state.runtime.selected_comment_index
        row.label(text=item.label)


class KITSU_PT_feedback(KITSU_PT_base, bpy.types.Panel):
    bl_idname = "KITSU_PT_feedback"
    bl_label = "Feedback"
    bl_order = 2

    @classmethod
    def poll(cls, context):
        return state.runtime.is_logged_in() and state.runtime.task is not None

    def draw(self, context):
        layout = self.layout
        # Shown here too, not just in Connection/Task: Feedback's own
        # operators (view/camera-background/checklist/save-attachments)
        # set the same shared status line, and it needs to be visible
        # right where the user is looking when one of them reports
        # something (e.g. the aspect-ratio mismatch warning).
        _draw_status(layout)

        comments = state.runtime.comments
        if not comments:
            layout.label(text="No comments yet.")
            return

        kitsu = context.window_manager.kitsu
        layout.template_list(
            "KITSU_UL_comments",
            "",
            kitsu,
            "comment_items",
            kitsu,
            "comment_active_index",
            rows=10,
        )

        selected = state.runtime.selected_comment_index
        if not (0 <= selected < len(comments)):
            return
        comment = comments[selected]
        ui_scale = context.preferences.system.ui_scale

        # The list above shows each comment as one cut-off line; the
        # selected one is shown here in full, wrapped to the sidebar.
        text = (comment.get("text") or "").strip()
        if text:
            box = layout.box()
            person = comment.get("person") or {}
            box.label(
                text=person.get("full_name") or person.get("email") or "Comment",
                icon="USER",
            )
            col = box.column(align=True)
            for line in _wrap_to_width(text, context.region.width - 60 * ui_scale, context):
                col.label(text=line)

        checklist = comment.get("checklist") or []
        if checklist:
            box = layout.box()
            box.label(text="Checklist")
            # Long to-dos wrap over several rows instead of being cut to
            # "can you...please?". The space left for text is the sidebar
            # width minus box padding and the checkbox icon.
            text_px = context.region.width - 100 * ui_scale
            for item_index, item in enumerate(checklist):
                icon = "CHECKBOX_HLT" if item.get("checked") else "CHECKBOX_DEHLT"
                lines = _wrap_to_width(item.get("text") or "", text_px, context)
                col = box.column(align=True)
                for line_index, line in enumerate(lines):
                    # Every row is the same toggle button, so clicking any
                    # part of a wrapped to-do ticks it; only the first row
                    # shows the checkbox. LEFT alignment keeps the text
                    # left-aligned (unembossed buttons center it otherwise).
                    row = col.row(align=True)
                    row.alignment = "LEFT"
                    op = row.operator(
                        "kitsu.toggle_checklist_item",
                        text=line,
                        icon=icon if line_index == 0 else "BLANK1",
                        emboss=False,
                    )
                    op.comment_index = selected
                    op.item_index = item_index

        previews = comment.get("previews") or []
        if previews:
            box = layout.box()
            box.label(text="Revisions")
            for preview_index, preview in enumerate(previews):
                self._draw_preview(box, selected, preview_index, preview)

        attachments = comment.get("attachment_files") or []
        if attachments:
            box = layout.box()
            box.label(text="Attachments")
            for attachment in attachments:
                row = box.row(align=True)
                icon_id = thumbnails.icon_id(f"attachment_{attachment.get('id')}")
                if icon_id:
                    row.label(text="", icon_value=icon_id)
                row.label(text=attachment.get("name") or attachment.get("extension") or "attachment")
            op = box.operator("kitsu.save_attachments", text="Save Attachment(s)", icon="EXPORT")
            op.comment_index = selected

    def _draw_preview(self, box, comment_index, preview_index, preview):
        row = box.row(align=True)
        icon_id = thumbnails.icon_id(f"preview_thumb_{preview.get('id')}")
        if icon_id:
            row.label(text="", icon_value=icon_id)
        label = f"Revision {preview.get('revision', '?')}"
        if preview.get("annotations"):
            label += " (with drawover)"
        row.label(text=label)

        buttons = box.row(align=True)
        if _is_video_preview(preview):
            op = buttons.operator("kitsu.add_timeline_markers", text="Add Timeline Markers")
            op.comment_index, op.preview_index = comment_index, preview_index
            op = buttons.operator("kitsu.show_video_drawovers", text="Show Drawovers in Viewport")
            op.comment_index, op.preview_index = comment_index, preview_index
        else:
            op = buttons.operator("kitsu.view_preview", text="View")
            op.comment_index, op.preview_index = comment_index, preview_index
            op = buttons.operator("kitsu.show_camera_background", text="Show as Camera Background")
            op.comment_index, op.preview_index = comment_index, preview_index


FEEDBACK_CLASSES = (KITSU_UL_comments, KITSU_PT_feedback)


class KITSU_PT_publish(KITSU_PT_base, bpy.types.Panel):
    bl_idname = "KITSU_PT_publish"
    bl_label = "Publish"
    bl_order = 3

    @classmethod
    def poll(cls, context):
        return state.runtime.is_logged_in() and state.runtime.task is not None

    def draw(self, context):
        layout = self.layout
        wm_props = context.window_manager.kitsu

        _draw_status(layout)

        layout.prop(wm_props, "status_id")
        layout.prop(wm_props, "comment")

        variations = state.runtime.publish_variations
        if variations:
            box = layout.box()
            box.label(text="Queued for publish (first = main preview):")
            for index, path in enumerate(variations):
                row = box.row(align=True)
                row.label(text=os.path.basename(path))
                op = row.operator("kitsu.remove_variation", text="", icon="X")
                op.index = index

        row = layout.row(align=True)
        row.operator("kitsu.add_variation_from_viewport", icon="IMAGE_DATA")
        row.operator("kitsu.add_variation_from_file", icon="FILE_IMAGE")

        layout.operator("kitsu.publish", icon="EXPORT")


class KITSU_PT_publish_capture(KITSU_PT_base, bpy.types.Panel):
    bl_idname = "KITSU_PT_publish_capture"
    bl_label = "Publish Capture"
    bl_parent_id = "KITSU_PT_publish"
    bl_options = {"DEFAULT_CLOSED"}

    @classmethod
    def poll(cls, context):
        return state.runtime.is_logged_in() and state.runtime.task is not None

    def draw(self, context):
        layout = self.layout
        job = state.runtime.capture_job
        if job is not None and not job.finished:
            box = layout.box()
            box.progress(factor=job.progress, type="BAR", text=job.stage_text)
            row = box.row()
            row.enabled = job.stage != "kitsu"  # an upload in progress can't be pulled back
            row.operator("kitsu.publish_capture_cancel", icon="CANCEL")
            return

        layout.label(text="Capture a frame range as a video and publish it.")
        layout.operator("kitsu.publish_capture", icon="RENDER_ANIMATION")

        last = state.runtime.last_capture
        if last is not None and last.stage == "done":
            row = layout.row(align=True)
            row.label(text=os.path.basename(last.spec.output_path), icon="CHECKMARK")
            row.operator("kitsu.open_capture_folder", text="", icon="FILE_FOLDER")


PUBLISH_CLASSES = (
    KITSU_PT_publish,
    KITSU_PT_publish_capture,
)
