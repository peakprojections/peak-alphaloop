"""End-to-end check used by the release builds (``alphaloop --self-test REPORT``).

Confirms the FFmpeg that will actually be used has the encoders we need, then
keys, loops and exports a tiny generated clip in every format. Results are
written as JSON because windowed builds have no console to print to.
"""

from __future__ import annotations

import json
import platform
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

from . import __version__
from .keying import preset
import numpy as np

from .media import (_SUBPROCESS, Segment, export_timeline, find_binary, probe,
                    read_alpha_range, read_frame, timeline_frame_count, Canvas)

REQUIRED_ENCODERS = ("libvpx-vp9", "prores_ks", "libx264", "libopus", "aac", "pcm_s16le")
# Needed to read transparent WebM sources (FFmpeg's built-in VP9 decoder drops alpha).
REQUIRED_DECODERS = ("libvpx-vp9",)


def run(report_path: Path | None = None) -> int:
    report: dict[str, object] = {"version": __version__, "python": sys.version.split()[0],
                                 "platform": platform.platform(), "frozen": bool(getattr(sys, "frozen", False)),
                                 "checks": {}}
    checks: dict[str, object] = report["checks"]  # type: ignore[assignment]
    started = time.monotonic()
    ok = True
    try:
        ffmpeg, ffprobe = find_binary("ffmpeg"), find_binary("ffprobe")
        checks["ffmpeg"] = ffmpeg
        checks["ffprobe"] = ffprobe
        version = subprocess.run([ffmpeg, "-hide_banner", "-version"], capture_output=True, text=True,
                                 stdin=subprocess.DEVNULL, **_SUBPROCESS).stdout.splitlines()
        checks["ffmpeg_version"] = version[0] if version else "unknown"
        encoders = subprocess.run([ffmpeg, "-hide_banner", "-encoders"], capture_output=True,
                                  text=True, stdin=subprocess.DEVNULL, **_SUBPROCESS).stdout
        missing = [name for name in REQUIRED_ENCODERS if f" {name} " not in encoders]
        checks["missing_encoders"] = missing
        if missing:
            raise RuntimeError(f"FFmpeg is missing encoders: {', '.join(missing)}")
        decoders = subprocess.run([ffmpeg, "-hide_banner", "-decoders"], capture_output=True,
                                  text=True, stdin=subprocess.DEVNULL, **_SUBPROCESS).stdout
        missing = [name for name in REQUIRED_DECODERS if f" {name} " not in decoders]
        checks["missing_decoders"] = missing
        if missing:
            raise RuntimeError(f"FFmpeg is missing decoders: {', '.join(missing)}")

        # Two copies of the app must never be able to listen on the same port
        # (Windows allows it with SO_REUSEADDR, which broke session links in 1.0.0).
        from http.server import BaseHTTPRequestHandler
        from .server import LocalServer
        first = LocalServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
        try:
            try:
                second = LocalServer(("127.0.0.1", first.server_address[1]), BaseHTTPRequestHandler)
            except OSError:
                checks["exclusive_port"] = True
            else:
                second.server_close()
                raise RuntimeError("A second server could bind the same port.")
        finally:
            first.server_close()

        with tempfile.TemporaryDirectory(prefix="alphaloop-selftest-") as folder:
            work = Path(folder)
            source = work / "source.mp4"
            subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                            "-f", "lavfi", "-i", "color=black:s=96x64:r=24:d=1,"
                            "drawbox=x=30:y=16:w=36:h=32:color=orange:t=fill",
                            "-f", "lavfi", "-i", "sine=f=440:d=1",
                            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
                            str(source)], check=True, capture_output=True,
                           stdin=subprocess.DEVNULL, **_SUBPROCESS)
            info = probe(source)
            segments = [Segment(source, 0, 0.5), Segment(source, 0.5, 1.0, reverse=True)]
            expected = timeline_frame_count(segments, Canvas.of(info), True)
            outputs = {}
            for export_format, suffix, key in (("webm", ".webm", True), ("prores", ".mov", True),
                                               ("mp4", ".mp4", False)):
                output = work / f"out{suffix}"
                export_timeline(segments, output, preset("hard"), export_format,  # type: ignore[arg-type]
                                remove_background=key, mirror_loop=True, include_audio=True)
                frames = probe(output).frame_count
                alpha = read_alpha_range(output) if key else None
                outputs[export_format] = {"bytes": output.stat().st_size, "frames": frames,
                                          "alpha_range": alpha}
                if key and alpha != (0, 255):
                    raise RuntimeError(f"{export_format}: expected alpha 0-255, got {alpha}")
                if abs(frames - expected) > 1:
                    raise RuntimeError(f"{export_format}: expected {expected} frames, got {frames}")
            checks["exports"] = outputs

            # Re-import the transparent WebM, flip it without keying, and make sure the
            # transparency survives and the picture is mirrored.
            alpha_source = work / "out.webm"
            if not probe(alpha_source).has_alpha:
                raise RuntimeError("Transparent WebM was not detected as having alpha.")
            flipped = work / "flipped.webm"
            export_timeline([Segment(alpha_source, flip_h=True)], flipped, preset("hard"), "webm",
                            remove_background=False)
            before = read_frame(alpha_source, 0.1)
            after = read_frame(flipped, 0.1)
            mirrored = before[:, ::-1]
            error = float(np.abs(after.astype(int) - mirrored.astype(int)).mean())
            checks["flip_alpha_roundtrip"] = {"channels": int(after.shape[2]), "mean_error": round(error, 2)}
            if after.shape[2] != 4 or error > 6:
                raise RuntimeError(f"Flipping a transparent clip failed (channels {after.shape[2]}, "
                                   f"error {error:.1f}).")
    except Exception as error:  # report everything
        ok = False
        report["error"] = f"{type(error).__name__}: {error}"
        report["traceback"] = traceback.format_exc()
    report["ok"] = ok
    report["seconds"] = round(time.monotonic() - started, 2)
    text = json.dumps(report, indent=2)
    if report_path is not None:
        Path(report_path).write_text(text, encoding="utf-8")
    if sys.stdout is not None:
        print(text)
    return 0 if ok else 1
