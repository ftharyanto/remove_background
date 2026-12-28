"""Remove Background - Blender 5.x Video Sequence Editor add-on.

Ported from tin2tin/remove_background (Blender 3.x/4.x) to Blender 5.x:

* uses the new ``sequence_editor.strips`` API (``strips.new_image`` etc.)
* runs rembg in a separate, user-configurable Python environment instead of
  pip-installing it into Blender (no administrator rights needed)
* keeps the source strip (muted) and puts the cut-out image sequence above it,
  copying its transform, crop, timing and audio
* refines the mask edge and removes the old backdrop colour from the edge
  pixels (no grey halo)
* runs in the background: the worker process is polled with a Blender
  application timer, so the interface stays responsive and progress is shown
  in the status bar.  Strip > Remove Background starts the job and
  Strip > Cancel Background Removal stops it.
"""

import json
import os
import queue
import shutil
import subprocess
import threading
import time

import bpy


def _default_python():
    if os.name == "nt":
        return os.path.join(
            os.path.expanduser("~"),
            ".remove_background",
            "venv",
            "Scripts",
            "python.exe",
        )
    return os.path.join(
        os.path.expanduser("~"), ".remove_background", "venv", "bin", "python"
    )


MODEL_ITEMS = [
    (
        "u2net_human_seg",
        "People - U2-Net Human (fast)",
        "Best for a person in front of a clean background; about 0.6 s per frame on CPU",
    ),
    (
        "birefnet-general-lite",
        "People / objects - BiRefNet Lite (slow, finer)",
        "Finer hair detail, but roughly 15-25 s per frame on CPU",
    ),
    (
        "u2net",
        "General objects - U2-Net (fast)",
        "General purpose objects; the model is downloaded on first use if missing",
    ),
]


# Currently running job state (module level so the timer keeps it alive).
_ACTIVE = None
_POLL_INTERVAL = 0.2


def _get_prefs(context):
    try:
        return context.preferences.addons[__package__].preferences
    except Exception:
        return None


def _status_text(text):
    try:
        bpy.context.workspace.status_text_set(text)
    except Exception:
        pass


def _status_draw(header, context):
    """Custom status bar draw: progress text plus a clickable Cancel button."""
    st = _ACTIVE
    if st is None:
        return
    try:
        row = header.layout.row(align=True)
        row.label(
            text="Remove Background: %d / %d frames"
            % (st.get("frames", 0), st.get("expected", 0))
        )
        row.operator(
            SEQUENCER_OT_cancel_remove_background.bl_idname,
            text="Cancel",
            icon="CANCEL",
        )
    except Exception:
        pass


def _status_refresh():
    """Install/refresh the status bar draw function (also triggers redraw)."""
    try:
        bpy.context.workspace.status_text_set(_status_draw)
    except Exception:
        pass


def _report_error(message):
    print("Remove Background:", message)
    _status_text(None)
    try:
        wm = bpy.context.window_manager

        def draw(self, context):
            col = self.layout.column(align=True)
            for line in str(message).splitlines()[:8]:
                col.label(text=line[:120])

        wm.popup_menu(draw, title="Remove Background failed", icon="ERROR")
    except Exception:
        pass


class RemoveBackgroundPreferences(bpy.types.AddonPreferences):
    bl_idname = __package__

    model: bpy.props.EnumProperty(
        name="AI Model",
        items=MODEL_ITEMS,
        default="u2net_human_seg",
        description="Segmentation model used by rembg",
    )
    device: bpy.props.EnumProperty(
        name="Device",
        items=[
            (
                "AUTO",
                "Auto (GPU if available)",
                "Use the NVIDIA GPU (CUDA) when onnxruntime-gpu provides CUDAExecutionProvider, otherwise use the CPU",
            ),
            (
                "GPU",
                "GPU (NVIDIA CUDA)",
                "Force the GPU; requires a CUDA-capable NVIDIA GPU and onnxruntime-gpu in the worker environment",
            ),
            (
                "CPU",
                "CPU",
                "Always run on the CPU",
            ),
        ],
        default="AUTO",
        description="Processing device used by the onnxruntime inference session",
    )
    python_path: bpy.props.StringProperty(
        name="Python Executable",
        subtype="FILE_PATH",
        default=_default_python(),
        description=(
            "Python interpreter of a virtual environment containing "
            "rembg, onnxruntime (or onnxruntime-gpu for CUDA), Pillow, numpy and PyAV"
        ),
    )

    def draw(self, context):
        layout = self.layout
        col = layout.column(align=True)
        col.prop(self, "model")
        col.prop(self, "device")
        col.prop(self, "python_path")
        if self.device != "CPU":
            layout.label(
                text="GPU needs an NVIDIA GPU with CUDA and onnxruntime-gpu in the environment",
                icon="INFO",
            )
        py = bpy.path.abspath(self.python_path)
        if not os.path.isfile(py):
            box = layout.box()
            row = box.row()
            row.alert = True
            row.label(text="Python environment not found:", icon="ERROR")
            box.label(text=py)
            box.label(
                text="Create it with uv or pip and install: rembg onnxruntime pillow numpy av"
            )
        else:
            layout.label(
                text="Tip: first use may download the selected AI model.",
                icon="INFO",
            )


def _pick_strip(se):
    strips = list(se.strips)
    active = se.active_strip
    if (
        active is not None
        and active.type in {"MOVIE", "IMAGE"}
        and active.select
        and any(s.name == active.name for s in strips)
    ):
        return active
    sel = [s for s in strips if s.select and s.type in {"MOVIE", "IMAGE"}]
    if len(sel) == 1:
        return sel[0]
    if len(sel) > 1:
        raise ValueError("Please select only one Movie or Image strip.")
    if (
        active is not None
        and active.type in {"MOVIE", "IMAGE"}
        and any(s.name == active.name for s in strips)
    ):
        return active
    raise ValueError("Select a Movie or Image strip in the Video Sequencer.")


def _snapshot(strip):
    return {
        "scene": bpy.context.scene.name,
        "strip": strip.name,
        "type": strip.type,
        "channel": strip.channel,
        "start": strip.frame_final_start,
        "end": strip.frame_final_end,
        "duration": strip.frame_final_duration,
        "transform": {
            "scale_x": strip.transform.scale_x,
            "scale_y": strip.transform.scale_y,
            "offset_x": strip.transform.offset_x,
            "offset_y": strip.transform.offset_y,
            "rotation": strip.transform.rotation,
        },
        "crop": {
            "min_x": strip.crop.min_x,
            "max_x": strip.crop.max_x,
            "min_y": strip.crop.min_y,
            "max_y": strip.crop.max_y,
        },
        "blend_type": strip.blend_type,
        "color_multiply": strip.color_multiply,
        "color_saturation": strip.color_saturation,
        "use_flip_x": strip.use_flip_x,
        "use_flip_y": strip.use_flip_y,
        "colorspace": strip.colorspace_settings.name,
        "single_image": strip.type == "IMAGE" and len(strip.elements) == 1,
    }


def _prepare(context, strip, output_dir):
    """Validate settings, create the output folder and write the job file."""
    prefs = _get_prefs(context)
    model = prefs.model if prefs else "u2net_human_seg"
    device = (prefs.device if prefs else "AUTO").lower()
    py = (
        bpy.path.abspath(prefs.python_path)
        if prefs and prefs.python_path.strip()
        else _default_python()
    )
    if not os.path.isfile(py):
        raise RuntimeError(
            "Python environment not found:\n%s\n\n"
            "Create the environment and install rembg, onnxruntime, "
            "Pillow, numpy and PyAV, or set the path in the add-on "
            "preferences." % py
        )
    worker_src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "worker.py")
    if not os.path.isfile(worker_src):
        raise RuntimeError("Add-on worker script missing: %s" % worker_src)

    if strip.type == "MOVIE":
        source = bpy.path.abspath(strip.filepath)
        if not os.path.isfile(source):
            raise RuntimeError("Source movie not found:\n%s" % source)
        stem = os.path.splitext(os.path.basename(source))[0]
        default_out = os.path.join(os.path.dirname(source), stem + "_nobg_frames")
        start = max(0, int(strip.frame_offset_start))
        count = int(strip.frame_final_duration)
        if count <= 0:
            count = int(strip.frame_duration)
        job = {"kind": "movie", "input": source, "start": start, "count": count}
        source_path = source
    else:  # IMAGE
        directory = bpy.path.abspath(strip.directory) if strip.directory else ""
        files = []
        for elem in strip.elements:
            name = elem.filename
            path = name if os.path.isabs(name) else os.path.join(directory, name)
            files.append(os.path.normpath(path))
        if not files:
            raise RuntimeError("The image strip has no frames.")
        missing = [p for p in files if not os.path.isfile(p)]
        if missing:
            raise RuntimeError("Source image not found:\n%s" % missing[0])
        stem = os.path.splitext(os.path.basename(files[0]))[0]
        default_out = os.path.join(os.path.dirname(files[0]), stem + "_nobg_frames")
        job = {"kind": "images", "images": files, "start": 0, "count": len(files)}
        source_path = files[0]

    if output_dir.strip():
        out_dir = bpy.path.abspath(output_dir.strip())
    else:
        out_dir = default_out
    os.makedirs(out_dir, exist_ok=True)
    for name in os.listdir(out_dir):
        if name.startswith("frame_") and name.endswith(".png"):
            try:
                os.remove(os.path.join(out_dir, name))
            except OSError:
                pass
    job.update({"out_dir": out_dir, "model": model, "device": device})
    job_path = os.path.join(out_dir, "_remove_background_job.json")
    with open(job_path, "w", encoding="utf-8") as fh:
        json.dump(job, fh, indent=2)

    # Stage a copy of the worker inside the (real, non-redirected) output
    # folder.  When Blender is installed from the Microsoft Store its
    # extension files live behind an MSIX-redirected AppData path that an
    # external Python interpreter cannot open.
    worker = os.path.join(out_dir, "_remove_background_worker.py")
    try:
        shutil.copyfile(worker_src, worker)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("Could not stage worker script: %s" % exc)

    return {
        "out_dir": out_dir,
        "job_path": job_path,
        "job": job,
        "expected": int(job["count"]),
        "py": py,
        "worker": worker,
        "source_path": source_path,
    }


def _cleanup(st, remove_partial=False):
    wm = st.get("wm")
    if wm is not None:
        try:
            wm.progress_end()
        except Exception:
            pass
    proc = st.get("proc")
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
        except Exception:
            pass
    if remove_partial:
        try:
            for name in os.listdir(st["out_dir"]):
                if name.startswith("frame_") and name.endswith(".png"):
                    os.remove(os.path.join(st["out_dir"], name))
        except Exception:
            pass
    _status_text(None)


def _finish_job(st):
    """Add the transparent image strip and mute the source strip."""
    snap = st["snap"]
    count = int(st["done"])
    out_dir = st["out_dir"]
    source_path = st["source_path"]

    sc = bpy.data.scenes.get(snap["scene"])
    if sc is None:
        raise RuntimeError("The scene was closed while the job was running.")
    se = sc.sequence_editor
    if se is None:
        raise RuntimeError("The Video Sequencer was removed while the job ran.")
    strips = se.strips
    old = next((s for s in strips if s.name == snap["strip"]), None)

    files = ["frame_%04d.png" % i for i in range(1, count + 1)]
    first = os.path.join(out_dir, files[0])

    used = {s.channel for s in strips if s.type != "SOUND" and not s.mute}
    channel = snap["channel"] + 1
    while channel in used and channel < 128:
        channel += 1

    new = strips.new_image("Removed_Background_" + snap["strip"], first, channel, snap["start"])
    for name in files[1:]:
        new.elements.append(name)

    if snap["single_image"]:
        try:
            new.frame_final_duration = snap["duration"]
        except Exception:
            pass
    else:
        new.frame_final_duration = count

    # Match the look, framing and timing of the source strip.
    new.blend_type = snap["blend_type"]
    new.alpha_mode = "STRAIGHT"
    for key, value in snap["transform"].items():
        try:
            setattr(new.transform, key, value)
        except Exception:
            pass
    for key, value in snap["crop"].items():
        try:
            setattr(new.crop, key, value)
        except Exception:
            pass
    for key in ("color_multiply", "color_saturation", "use_flip_x", "use_flip_y"):
        try:
            setattr(new, key, snap[key])
        except Exception:
            pass
    try:
        new.colorspace_settings.name = snap["colorspace"]
    except Exception:
        pass
    try:
        new.frame_final_start = snap["start"]
        new.frame_final_end = snap["start"] + (
            snap["duration"] if snap["single_image"] else count
        )
    except Exception:
        pass

    # Keep the source strip as a muted backup so its background cannot
    # show through the transparent cut-out.
    if old is not None:
        old.mute = True

    # Preserve the movie's audio: Blender 5.x movie strips do not add a
    # sound strip automatically when created from Python.
    if snap["type"] == "MOVIE":
        src_norm = os.path.normcase(os.path.abspath(source_path))
        has_audio = False
        for s in strips:
            if s.type == "SOUND" and not s.mute:
                try:
                    sp = os.path.normcase(
                        os.path.abspath(bpy.path.abspath(s.sound.filepath))
                    )
                    if sp == src_norm:
                        has_audio = True
                        break
                except Exception:
                    pass
        if not has_audio:
            all_used = {s.channel for s in strips}
            ch = 1
            while ch in all_used and ch < 128:
                ch += 1
            try:
                strips.new_sound(
                    "Removed_Background_%s_audio" % os.path.basename(source_path),
                    source_path,
                    ch,
                    snap["start"],
                )
            except Exception:
                pass  # no audio stream or unsupported codec is non-fatal

    try:
        for s in strips:
            s.select = s == new
        se.active_strip = new
    except Exception:
        pass
    try:
        bpy.ops.sequencer.refresh_all()
    except Exception:
        pass
    try:
        bpy.ops.ed.undo_push(message="Remove Background")
    except Exception:
        pass
    _status_text("Remove Background: done (%d frames)" % count)
    bpy.app.timers.register(
        lambda: (_status_text(None), None)[1], first_interval=6.0
    )


def _abort(st, message):
    global _ACTIVE
    if st is not None:
        _cleanup(st, remove_partial=True)
    _ACTIVE = None
    _report_error(message)


def _poll():
    """Application timer: drains worker output and finishes the job."""
    global _ACTIVE
    st = _ACTIVE
    if st is None:
        return None

    q = st["queue"]
    while True:
        try:
            line = q.get_nowait()
        except queue.Empty:
            break
        if line is None:
            st["reader_done"] = True
            continue
        if not line:
            continue
        st["log"].append(line)
        if len(st["log"]) > 40:
            st["log"].pop(0)
        if line.startswith("PROGRESS "):
            try:
                parts = line.split()
                st["frames"] = int(parts[1])
                total = int(parts[2])
                wm = st.get("wm")
                if wm is not None:
                    try:
                        wm.progress_update(st["frames"])
                    except Exception:
                        pass
                _status_refresh()
            except Exception:
                pass
        elif line.startswith("DONE "):
            try:
                st["done"] = int(line.split()[1])
            except Exception:
                st["error"] = "Invalid worker response: %s" % line
        elif line.startswith("ERROR "):
            st["error"] = line[6:].strip()

    if st.get("error"):
        msg = st["error"]
        _abort(st, "Background removal failed: %s" % msg)
        return None

    if st.get("done") is not None:
        proc = st.get("proc")
        if proc is not None and proc.poll() is None:
            try:
                proc.wait(timeout=2)
            except Exception:
                pass
        _cleanup(st)
        _ACTIVE = None
        try:
            _finish_job(st)
        except Exception as exc:  # noqa: BLE001
            import traceback

            traceback.print_exc()
            _report_error("Could not add result strip: %s" % exc)
        return None

    if st.get("reader_done"):
        proc = st.get("proc")
        rc = proc.poll() if proc is not None else None
        if rc is None and proc is not None:
            try:
                rc = proc.wait(timeout=1)
            except Exception:
                pass
        log_tail = " | ".join(st["log"][-3:]) if st.get("log") else ""
        msg = "Worker stopped unexpectedly (exit code %s)." % rc
        if log_tail:
            msg += " " + log_tail
        _abort(st, msg)
        return None

    return _POLL_INTERVAL


class SEQUENCER_OT_remove_background(bpy.types.Operator):
    """Remove the background of the selected Movie or Image strip"""

    bl_idname = "vse.remove_background"
    bl_label = "Remove Background"
    bl_options = {"REGISTER", "UNDO"}
    bl_description = (
        "Run AI background removal on the selected Movie or Image strip and "
        "place the transparent cut-out above it"
    )

    output_dir: bpy.props.StringProperty(
        name="Output Folder",
        subtype="DIR_PATH",
        default="",
        description=(
            "Folder for the transparent PNG frames. Leave empty to save next "
            "to the source media as <name>_nobg_frames"
        ),
    )

    @classmethod
    def poll(cls, context):
        sc = context.scene
        se = sc.sequence_editor if sc else None
        if not se:
            return False
        return any(s.select and s.type in {"MOVIE", "IMAGE"} for s in se.strips)

    def execute(self, context):
        global _ACTIVE
        if _ACTIVE is not None:
            self.report({"ERROR"}, "A Remove Background job is already running.")
            return {"CANCELLED"}
        se = context.scene.sequence_editor
        try:
            strip = _pick_strip(se)
            snap = _snapshot(strip)
            prep = _prepare(context, strip, self.output_dir)
        except Exception as exc:  # noqa: BLE001
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}

        cmd = [prep["py"], "-u", prep["worker"], "--job", prep["job_path"]]
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        kwargs = {}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
                **kwargs,
            )
        except Exception as exc:  # noqa: BLE001
            self.report({"ERROR"}, "Could not start worker: %s" % exc)
            return {"CANCELLED"}

        q = queue.Queue()

        def _reader(p, out_queue):
            try:
                for line in p.stdout:
                    out_queue.put(line.rstrip("\r\n"))
            except Exception:
                pass
            finally:
                out_queue.put(None)

        threading.Thread(target=_reader, args=(proc, q), daemon=True).start()

        wm = context.window_manager
        try:
            wm.progress_begin(0, max(1, prep["expected"]))
        except Exception:
            wm = None

        _ACTIVE = {
            "snap": snap,
            "out_dir": prep["out_dir"],
            "job_path": prep["job_path"],
            "job": prep["job"],
            "expected": prep["expected"],
            "py": prep["py"],
            "worker": prep["worker"],
            "source_path": prep["source_path"],
            "proc": proc,
            "queue": q,
            "log": [],
            "frames": 0,
            "done": None,
            "error": None,
            "reader_done": False,
            "wm": wm,
            "t0": time.time(),
        }
        _status_refresh()
        bpy.app.timers.register(_poll, first_interval=0.2)
        return {"FINISHED"}


class SEQUENCER_OT_cancel_remove_background(bpy.types.Operator):
    """Cancel the running background removal job"""

    bl_idname = "vse.cancel_remove_background"
    bl_label = "Cancel Background Removal"
    bl_options = {"REGISTER"}

    @classmethod
    def poll(cls, context):
        return _ACTIVE is not None

    def execute(self, context):
        global _ACTIVE
        st = _ACTIVE
        _ACTIVE = None
        if st is not None:
            _cleanup(st, remove_partial=True)
        self.report({"INFO"}, "Background removal cancelled.")
        return {"FINISHED"}


def _menu_func(self, context):
    self.layout.separator()
    self.layout.operator(
        SEQUENCER_OT_remove_background.bl_idname, icon="IMAGE_DATA"
    )
    if _ACTIVE is not None:
        self.layout.operator(
            SEQUENCER_OT_cancel_remove_background.bl_idname, icon="CANCEL"
        )


_classes = (
    RemoveBackgroundPreferences,
    SEQUENCER_OT_remove_background,
    SEQUENCER_OT_cancel_remove_background,
)


def register():
    for cls in _classes:
        bpy.utils.register_class(cls)
    bpy.types.SEQUENCER_MT_strip.append(_menu_func)


def unregister():
    global _ACTIVE
    try:
        bpy.types.SEQUENCER_MT_strip.remove(_menu_func)
    except Exception:
        pass
    if _ACTIVE is not None:
        try:
            _cleanup(_ACTIVE, remove_partial=True)
        except Exception:
            pass
        _ACTIVE = None
    try:
        bpy.app.timers.unregister(_poll)
    except Exception:
        pass
    for cls in reversed(_classes):
        bpy.utils.unregister_class(cls)
