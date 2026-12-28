# Changelog

## 1.2.0
- Status bar job feedback with a clickable **Cancel** button (custom status-bar draw).
- New **Device** preference: *Auto (GPU if available)* (default), *GPU (NVIDIA CUDA)*, *CPU*.
- Worker selects `CUDAExecutionProvider` when available; Auto falls back to CPU if CUDA cannot start; forced GPU reports a clear error when CUDA is missing.
- Added README/CREDITS/license/provenance for the Blender 5.x port.

## 1.1.0
- Blender 5.x `sequence_editor.strips` port (replaces removed `sequences` API).
- External Python worker environment (rembg, onnxruntime, Pillow, numpy, PyAV) instead of installing into Blender's Python.
- Timer-based background job runner with status-bar progress and Cancel operator.
- Smoothstep alpha tightening and uniform-backdrop colour decontamination.
- Preserves transform/crop/blend/timing and audio; mutes the source strip.
- Stages worker script in the output folder for Microsoft Store Blender installs.

## 1.0.0
- Initial Blender 5.x port of tin2tin/remove_background.
