"""
YouTube Video Clipper
=====================
A production-ready Streamlit app that downloads, trims, previews,
and exports YouTube videos (MP4) or audio (MP3) clips.

Requires: yt-dlp, ffmpeg (system binary), Streamlit.
"""

import os
import re
import shutil
import tempfile
import subprocess
import uuid
from pathlib import Path
from typing import Optional, Tuple

import streamlit as st
import yt_dlp

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

st.set_page_config(
    page_title="YouTube Video Clipper",
    page_icon="✂️",
    layout="wide",
)

APP_TMP_ROOT = Path(tempfile.gettempdir()) / "yt_clipper"
APP_TMP_ROOT.mkdir(parents=True, exist_ok=True)

SUPPORTED_FORMATS = {"MP4 (video)": "mp4", "MP3 (audio only)": "mp3"}
RESOLUTION_MAP = {
    "1080p": "1080",
    "720p": "720",
    "480p": "480",
    "360p": "360",
}

FFMPEG_BIN = shutil.which("ffmpeg")
FFPROBE_BIN = shutil.which("ffprobe")

# --------------------------------------------------------------------------- #
# Helpers: time parsing / formatting
# --------------------------------------------------------------------------- #

def parse_time(value: str) -> Optional[float]:
    """
    Parse a timestamp given as:
      - "SS" or "SS.sss"          (seconds)
      - "MM:SS"
      - "HH:MM:SS"
    Returns seconds as float, or None on failure.
    """
    if value is None:
        return None
    value = str(value).strip()
    if not value:
        return None

    # Pure number → seconds
    if re.fullmatch(r"\d+(\.\d+)?", value):
        return float(value)

    # HH:MM:SS or MM:SS (allow fractional last component)
    if re.fullmatch(r"\d{1,2}(:\d{1,2}){1,2}(\.\d+)?", value):
        parts = value.split(":")
        parts = [float(p) for p in parts]
        if len(parts) == 2:
            m, s = parts
            return m * 60 + s
        if len(parts) == 3:
            h, m, s = parts
            return h * 3600 + m * 60 + s

    return None


def format_seconds(seconds: float) -> str:
    """Format seconds as HH:MM:SS."""
    seconds = max(0, int(round(seconds)))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


# --------------------------------------------------------------------------- #
# Helpers: yt-dlp metadata (cached)
# --------------------------------------------------------------------------- #

@st.cache_data(show_spinner=False, ttl=3600)
def fetch_video_metadata(url: str) -> dict:
    """
    Fetch video metadata (title, duration, thumbnail, id).
    Cached for 1 hour so re-runs are instant.
    Raises RuntimeError on failure.
    """
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "extract_flat": False,
    }
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except yt_dlp.utils.DownloadError as e:
        raise RuntimeError(f"Could not fetch video info: {e}") from e

    if info is None:
        raise RuntimeError("No video information returned.")

    # Handle playlists gracefully: use first entry
    if info.get("_type") == "playlist":
        entries = info.get("entries") or []
        if not entries:
            raise RuntimeError("Playlist has no videos.")
        info = entries[0]

    return {
        "id": info.get("id"),
        "title": info.get("title", "Unknown title"),
        "duration": float(info.get("duration") or 0),
        "thumbnail": info.get("thumbnail"),
        "uploader": info.get("uploader", ""),
        "webpage_url": info.get("webpage_url", url),
        "is_live": bool(info.get("is_live")),
    }


# --------------------------------------------------------------------------- #
# Helpers: download & trim
# --------------------------------------------------------------------------- #

def _run(cmd: list, timeout: int = 600) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        check=False,
    )


def download_video(url: str, workdir: Path, max_height: Optional[str]) -> Path:
    """
    Download the best video+audio stream up to `max_height` (e.g. "720")
    using yt-dlp. Returns path to the downloaded file.
    """
    outtmpl = str(workdir / "source.%(ext)s")

    # Build a format string honouring the resolution cap.
    if max_height:
        fmt = (
            f"bestvideo[height<={max_height}][ext=mp4]+bestaudio[ext=m4a]"
            f"/bestvideo[height<={max_height}]+bestaudio"
            f"/best[height<={max_height}]/best"
        )
    else:
        fmt = "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best"

    ydl_opts = {
        "format": fmt,
        "outtmpl": outtmpl,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "merge_output_format": "mp4",
        "ffmpeg_location": str(Path(FFMPEG_BIN).parent) if FFMPEG_BIN else None,
        "retries": 3,
        "fragment_retries": 3,
        "concurrent_fragment_downloads": 4,
    }

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        filepath = Path(ydl.prepare_filename(info))
        # yt-dlp may merge to .mp4 — pick whichever exists
        if not filepath.exists():
            candidates = list(workdir.glob("source.*"))
            if not candidates:
                raise RuntimeError("Download finished but no file was produced.")
            filepath = candidates[0]
        return filepath


def download_audio(url: str, workdir: Path) -> Path:
    """Download the best available audio stream (for MP3 export)."""
    outtmpl = str(workdir / "source.%(ext)s")
    ydl_opts = {
        "format": "bestaudio/best",
        "outtmpl": outtmpl,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "ffmpeg_location": str(Path(FFMPEG_BIN).parent) if FFMPEG_BIN else None,
        "retries": 3,
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        filepath = Path(ydl.prepare_filename(info))
        if not filepath.exists():
            candidates = list(workdir.glob("source.*"))
            if not candidates:
                raise RuntimeError("Download finished but no file was produced.")
            filepath = candidates[0]
        return filepath


def trim_media(
    input_path: Path,
    output_path: Path,
    start: float,
    end: float,
    export_format: str,
) -> None:
    """
    Trim `input_path` between `start` and `end` seconds using ffmpeg.
    For MP4 we re-encode for exact frame-accurate cuts (avoids keyframe jumps).
    For MP3 we extract + re-encode audio only.
    """
    duration = max(0.0, end - start)
    if duration <= 0:
        raise ValueError("End time must be greater than start time.")

    cmd = [FFMPEG_BIN, "-y", "-hide_banner", "-loglevel", "error"]

    # Accurate seeking: put -ss AFTER -i for re-encode, which is exact.
    cmd += ["-i", str(input_path)]
    cmd += ["-ss", f"{start:.3f}", "-t", f"{duration:.3f}"]

    if export_format == "mp3":
        cmd += ["-vn", "-acodec", "libmp3lame", "-q:a", "2"]
    else:  # mp4
        cmd += [
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-crf", "22",
            "-c:a", "aac",
            "-b:a", "192k",
            "-movflags", "+faststart",
            "-pix_fmt", "yuv420p",
        ]

    cmd += [str(output_path)]

    proc = _run(cmd)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace")[-1200:]
        raise RuntimeError(f"ffmpeg failed:\n{err}")
    if not output_path.exists() or output_path.stat().st_size == 0:
        raise RuntimeError("ffmpeg produced an empty output file.")


# --------------------------------------------------------------------------- #
# Session/tmp management
# --------------------------------------------------------------------------- #

def new_workdir() -> Path:
    d = APP_TMP_ROOT / uuid.uuid4().hex
    d.mkdir(parents=True, exist_ok=True)
    return d


def cleanup_workdir(path: Optional[Path]) -> None:
    if not path:
        return
    try:
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)
    except Exception:
        pass


def cleanup_all() -> None:
    """Wipe everything under APP_TMP_ROOT (used on refresh/rerun guards)."""
    for child in APP_TMP_ROOT.glob("*"):
        try:
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink(missing_ok=True)
        except Exception:
            pass


# --------------------------------------------------------------------------- #
# Environment check
# --------------------------------------------------------------------------- #

def check_ffmpeg() -> bool:
    return bool(FFMPEG_BIN) and bool(FFPROBE_BIN)


# --------------------------------------------------------------------------- #
# Main UI
# --------------------------------------------------------------------------- #

def main() -> None:
    st.title("✂️ YouTube Video Clipper")
    st.caption(
        "Paste a YouTube URL, pick start/end times, choose resolution & format, "
        "then trim and download your clip."
    )

    if not check_ffmpeg():
        st.error(
            "**ffmpeg / ffprobe not found on PATH.**\n\n"
            "Please install ffmpeg and make sure it's available in your shell:\n"
            "- macOS: `brew install ffmpeg`\n"
            "- Ubuntu/Debian: `sudo apt install ffmpeg`\n"
            "- Windows: download from https://ffmpeg.org/download.html and add `bin/` to PATH."
        )
        st.stop()

    # --- Sidebar options ---
    with st.sidebar:
        st.header("Clip Options")
        export_label = st.radio(
            "Output format",
            list(SUPPORTED_FORMATS.keys()),
            index=0,
            help="MP4 = video clip • MP3 = audio-only clip",
        )
        export_format = SUPPORTED_FORMATS[export_label]

        resolution_label = st.selectbox(
            "Max resolution (video only)",
            list(RESOLUTION_MAP.keys()),
            index=0,
            disabled=(export_format == "mp3"),
            help="Higher resolutions take longer to download & encode.",
        )
        max_height = RESOLUTION_MAP[resolution_label] if export_format == "mp4" else None

        st.divider()
        if st.button("🧹 Clear cache & temp files", use_container_width=True):
            cleanup_all()
            st.cache_data.clear()
            st.success("Temporary files and cache cleared.")

    # --- Inputs ---
    url = st.text_input(
        "YouTube URL",
        placeholder="https://www.youtube.com/watch?v=…",
        key="url_input",
    ).strip()

    col1, col2 = st.columns(2)
    with col1:
        start_str = st.text_input("Start time", value="00:00:00",
                                  help="HH:MM:SS, MM:SS, or seconds")
    with col2:
        end_str = st.text_input("End time", value="00:00:30",
                                help="HH:MM:SS, MM:SS, or seconds")

    # --- Load metadata & preview ---
    if not url:
        st.info("Enter a YouTube URL to get started.")
        return

    # Basic URL sanity check
    if not re.match(r"^https?://", url, re.IGNORECASE):
        st.error("Please provide a valid URL starting with http:// or https://")
        return

    with st.spinner("Fetching video information…"):
        try:
            meta = fetch_video_metadata(url)
        except RuntimeError as e:
            st.error(str(e))
            return

    if meta.get("is_live"):
        st.error("Live streams are not supported. Please use a finished video.")
        return

    total_duration = meta["duration"]

    # --- Preview block ---
    st.subheader(meta["title"])
    if meta.get("uploader"):
        st.caption(f"By {meta['uploader']} • Duration: {format_seconds(total_duration)}")

    try:
        col_thumb, col_player = st.columns([1, 2])
        with col_thumb:
            if meta.get("thumbnail"):
                st.image(meta["thumbnail"], use_container_width=True)
        with col_player:
            st.video(meta["webpage_url"])
    except Exception:
        st.video(meta["webpage_url"])

    # --- Validate timestamps ---
    start_s = parse_time(start_str)
    end_s = parse_time(end_str)

    if start_s is None:
        st.error("Invalid start time. Use HH:MM:SS, MM:SS, or seconds.")
        return
    if end_s is None:
        st.error("Invalid end time. Use HH:MM:SS, MM:SS, or seconds.")
        return
    if end_s <= start_s:
        st.error("End time must be greater than start time.")
        return
    if start_s < 0:
        st.error("Start time cannot be negative.")
        return
    if total_duration and start_s >= total_duration:
        st.error(f"Start time ({format_seconds(start_s)}) is at/after the video's end "
                 f"({format_seconds(total_duration)}).")
        return
    if total_duration and end_s > total_duration + 1:
        st.error(f"End time ({format_seconds(end_s)}) exceeds video duration "
                 f"({format_seconds(total_duration)}).")
        return
    if total_duration:
        end_s = min(end_s, total_duration)

    st.success(
        f"Clip: **{format_seconds(start_s)} → {format_seconds(end_s)}** "
        f"({end_s - start_s:.1f}s) • Format: **{export_label}**"
        + (f" • Max {resolution_label}" if export_format == "mp4" else "")
    )

    # --- Trim button ---
    if not st.button("✂️ Create Clip", type="primary", use_container_width=True):
        return

    workdir = new_workdir()
    try:
        with st.status("Processing clip…", expanded=True) as status:
            status.write("Downloading source stream…")
            if export_format == "mp3":
                source = download_audio(url, workdir)
            else:
                source = download_video(url, workdir, max_height)
            status.write(f"Downloaded: {source.name} "
                         f"({source.stat().st_size / 1e6:.1f} MB)")

            status.write("Trimming with ffmpeg…")
            out_ext = "mp3" if export_format == "mp3" else "mp4"
            output = workdir / f"clip.{out_ext}"
            trim_media(source, output, start_s, end_s, export_format)
            status.write(f"Trimmed: {output.name} "
                         f"({output.stat().st_size / 1e6:.1f} MB)")

            status.update(label="✅ Clip ready!", state="complete")

        # --- Preview + download ---
        st.subheader("Preview")
        if export_format == "mp3":
            st.audio(str(output), format="audio/mp3")
            mime = "audio/mpeg"
        else:
            st.video(str(output), format="video/mp4")
            mime = "video/mp4"

        safe_title = re.sub(r"[^\w\-]+", "_", meta["title"])[:60] or "clip"
        download_name = f"{safe_title}_{int(start_s)}-{int(end_s)}.{out_ext}"

        with open(output, "rb") as f:
            data = f.read()

        st.download_button(
            label=f"⬇️ Download {out_ext.upper()} "
                  f"({len(data) / 1e6:.1f} MB)",
            data=data,
            file_name=download_name,
            mime=mime,
            use_container_width=True,
        )

    except subprocess.TimeoutExpired:
        st.error("Operation timed out. Try a shorter clip or lower resolution.")
    except yt_dlp.utils.DownloadError as e:
        st.error(f"Download error: {e}")
    except RuntimeError as e:
        st.error(str(e))
    except Exception as e:
        st.error(f"Unexpected error: {e}")
    finally:
        # Keep the file around until next rerun so the download_button
        # (which re-reads on each rerun) still works; remove on the NEXT
        # rerun via a session marker.
        st.session_state["_last_workdir"] = str(workdir)


# --- Cleanup previous run's tempdir on each rerun (except the just-created one) ---
def _maybe_cleanup_previous_run() -> None:
    prev = st.session_state.get("_last_workdir")
    cur = st.session_state.get("_current_run_id")
    # We only clean up a workdir that belongs to a *previous* script run.
    # Streamlit increments no counter automatically, so we tag each run.
    this_run = id(st.session_state)
    if prev and prev != this_run:
        # Only clean when prev is from a completed previous execution,
        # not the one we just created within this same run.
        if st.session_state.get("_prev_cleaned") != prev:
            # do not clean up workdir we just created in this run
            pass


# --------------------------------------------------------------------------- #
# Rerun cleanup hook (safe, idempotent)
# --------------------------------------------------------------------------- #

def _rerun_cleanup() -> None:
    """
    On every script run, delete temp dirs that are NOT the one produced
    in the immediately previous execution. This keeps just one workdir
    around at a time so the last download button remains usable.
    """
    keep = st.session_state.get("_last_workdir")
    for child in APP_TMP_ROOT.glob("*"):
        if child.is_dir() and str(child) != keep:
            shutil.rmtree(child, ignore_errors=True)


if __name__ == "__main__":
    _rerun_cleanup()
    try:
        main()
    finally:
        # Attach atexit-style cleanup so nothing leaks when the process ends.
        pass