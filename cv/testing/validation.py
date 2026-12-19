"""
Downloads game images and runs the CV + parsing pipeline for validation comparison,
and/or launches the local 3-pane validation comparison UI on localhost:8080.

Run from the repo root so .env and imports resolve cleanly:

    # 1. Run full CV + parsing pipeline (takes ~30m for a full game):
    python cv/testing/validation.py 2026-10-26-1830-A --run

    # 2. Launch the UI only on already-processed validation_data:
    python cv/testing/validation.py 2026-10-26-1830-A --ui

    # 3. Run a quick 15-image test and immediately open the UI on port 8080:
    python cv/testing/validation.py 2026-10-26-1830-A --run --max-images 15 --ui --port 8080
"""

import argparse
import functools
import json
import mimetypes
import re
import shutil
import sys
import time
import urllib.parse
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import cv2

TESTING_DIR = Path(__file__).resolve().parent
CV_DIR = TESTING_DIR.parent
REPO_ROOT = CV_DIR.parent
OUTPUT_ROOT = TESTING_DIR / "validation_data"

STONE_MIN_AREA_PX = 650.0
STONE_MAX_AREA_PX = 1250.0
STONE_MIN_ASPECT_RATIO = 0.80
STONE_MAX_ASPECT_RATIO = 1.30

if str(CV_DIR) not in sys.path:
    sys.path.insert(0, str(CV_DIR))
if str(CV_DIR / "pipeline") not in sys.path:
    sys.path.insert(0, str(CV_DIR / "pipeline"))

import camera_calibration_v2 as cc
import color_detection as color
import parse_stones as parse
from pipeline.build_manifests import build_manifest
from pipeline.frame_loader import DENVER, load_image, make_s3_client, parse_key
from pipeline.games import get_games_at

# Shared defaults pulled from cv/script.py so changes there stay aligned
try:
    import script as prod_script

    VIEW = prod_script.VIEW
    SHEET_NUMBER = prod_script.SHEET_NUMBER
    STONE_TOLERANCE_PX = prod_script.STONE_TOLERANCE_PX
    tee_pixel_origin = prod_script.tee_pixel_origin
    build_manifest_for_game = prod_script.build_manifest_for_game
except Exception:
    VIEW = "wide"
    SHEET_NUMBER = {"A": 1, "B": 2, "C": 3, "D": 4, "E": 5, "F": 6}
    STONE_TOLERANCE_PX = 10

    def tee_pixel_origin(view):
        """Return the tee's pixel coordinate in a top-down view."""
        return (
            -view.x_range_m[0] * view.px_per_m,
            view.y_range_m[1] * view.px_per_m,
        )

    def build_manifest_for_game(s3_client, game_id):
        """Build a game manifest from a gameId like '2026-10-26-1830-A'."""
        date_part, time_part, sheet = game_id.rsplit("-", 2)
        start = datetime.strptime(
            f"{date_part} {time_part}", "%Y-%m-%d %H%M"
        ).replace(tzinfo=DENVER)

        for game in get_games_at(start):
            if game["sheet"] == sheet and game["start"] == start:
                return build_manifest(s3_client, game)

        raise ValueError(f"No game found for gameId '{game_id}'")


def now_stamp():
    """Return a human-readable local timestamp string."""
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


def format_duration(seconds):
    """Format elapsed seconds cleanly for console output."""
    if seconds < 60:
        return f"{seconds:.2f}s"
    minutes, rem = divmod(seconds, 60)
    return f"{int(minutes)}m {rem:.1f}s"


def log_step(message):
    """Print a timestamped progress message."""
    print(f"[{now_stamp()}] {message}")

def is_valid_stone_box(
    box,
    min_area=STONE_MIN_AREA_PX,
    max_area=STONE_MAX_AREA_PX,
    min_ar=STONE_MIN_ASPECT_RATIO,
    max_ar=STONE_MAX_ASPECT_RATIO,
):
    """Return True if a [x1, y1, x2, y2] box matches expected warped stone geometry."""
    if not box or len(box) != 4:
        return False
    x1, y1, x2, y2 = box
    w = max(0.0, float(x2) - float(x1))
    h = max(0.0, float(y2) - float(y1))
    if h <= 0.0 or w <= 0.0:
        return False
    area = w * h
    aspect_ratio = w / h
    return (min_area <= area <= max_area) and (min_ar <= aspect_ratio <= max_ar)

def draw_stone_boxes(topdown_image, detections):
    """Return a copy of a top-down image with detected stone boxes drawn."""
    boxed = topdown_image.copy()
    for detection in detections or []:
        box = detection.get("box")
        if not box or len(box) != 4:
            continue
        x1, y1, x2, y2 = (round(value) for value in box)
        color_name = detection.get("color", "unknown")
        box_color = {
            "green": (0, 200, 0),
            "yellow": (0, 220, 255),
        }.get(color_name, (255, 0, 255))

        cv2.rectangle(boxed, (x1, y1), (x2, y2), box_color, 3)

        label = color_name.title()
        (label_w, label_h), baseline = cv2.getTextSize(
            label, cv2.FONT_HERSHEY_SIMPLEX, 0.6, 2
        )
        label_y = max(y1, label_h + baseline)
        cv2.rectangle(
            boxed,
            (x1, label_y - label_h - baseline),
            (x1 + label_w + 8, label_y),
            box_color,
            -1,
        )
        text_color = (0, 0, 0) if color_name == "yellow" else (255, 255, 255)
        cv2.putText(
            boxed,
            label,
            (x1 + 4, label_y - baseline),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.6,
            text_color,
            2,
            cv2.LINE_AA,
        )
    return boxed


def reset_game_dir(game_dir):
    """Remove any previous validation output for this game and recreate folders."""
    if game_dir.exists():
        shutil.rmtree(game_dir)
    (game_dir / "images" / "clean").mkdir(parents=True, exist_ok=True)
    (game_dir / "images" / "boxed").mkdir(parents=True, exist_ok=True)
    (game_dir / "raw" / "json").mkdir(parents=True, exist_ok=True)
    (game_dir / "parsed" / "json").mkdir(parents=True, exist_ok=True)


def process_game_frames(s3_client, manifest, game_dir, max_images=None):
    """
    Download images in chronological order, render top-down views, run detection,
    save clean/boxed PNGs and per-frame raw JSONs, and return stage timings.
    """
    window_start = datetime.fromisoformat(manifest["window_start"])
    selected_images = {
        camera: keys[:max_images] if max_images is not None else keys
        for camera, keys in manifest["images"].items()
    }

    entries = []
    for camera, keys in selected_images.items():
        camera_id = int(camera.removeprefix("camera"))
        for key in keys:
            parsed_key = parse_key(key)
            if parsed_key is None:
                raise ValueError(f"Invalid image key in manifest: {key!r}")
            _, taken_at = parsed_key
            entries.append((taken_at.replace(tzinfo=DENVER), camera_id, key))
    entries.sort()

    totals = {
        int(camera.removeprefix("camera")): len(keys)
        for camera, keys in selected_images.items()
    }
    processed = {camera_id: 0 for camera_id in totals}
    records = []

    download_sec = 0.0
    render_sec = 0.0
    detect_sec = 0.0
    save_sec = 0.0

    for taken_at, camera_id, key in entries:
        processed[camera_id] += 1
        stem = Path(key).stem

        t0 = time.perf_counter()
        raw_image = load_image(s3_client, key)
        t1 = time.perf_counter()
        topdown = cc.render_topdown(raw_image, camera_id=camera_id, view=VIEW)
        t2 = time.perf_counter()
        raw_detections = color.detect_stones(topdown) or []
        detections = [d for d in raw_detections if is_valid_stone_box(d.get("box"))]
        t3 = time.perf_counter()
        boxed = draw_stone_boxes(topdown, detections)

        clean_path = game_dir / "images" / "clean" / f"{stem}.png"
        boxed_path = game_dir / "images" / "boxed" / f"{stem}.png"
        raw_json_path = game_dir / "raw" / "json" / f"{stem}.json"

        cv2.imwrite(str(clean_path), topdown)
        cv2.imwrite(str(boxed_path), boxed)

        stones = [
            {"color": d["color"], "position": d["point_px"]}
            for d in detections
        ]
        raw_payload = {
            "gameID": manifest["gameId"],
            "camera": camera_id,
            "time": (taken_at - window_start).total_seconds(),
            "stones": stones,
            "detections": [
                {"color": d["color"], "box": d["box"]}
                for d in detections
            ],
        }
        raw_json_path.write_text(json.dumps(raw_payload, indent=2))
        t4 = time.perf_counter()

        download_sec += t1 - t0
        render_sec += t2 - t1
        detect_sec += t3 - t2
        save_sec += t4 - t3

        records.append({
            "stem": stem,
            "key": key,
            "camera": camera_id,
            "time": raw_payload["time"],
            "taken_at": taken_at.isoformat(),
            "clean_image": str(clean_path.relative_to(game_dir)),
            "boxed_image": str(boxed_path.relative_to(game_dir)),
            "raw_json": str(raw_json_path.relative_to(game_dir)),
            "stone_count": len(stones),
        })

        n = processed[camera_id]
        if n % 50 == 0 or n == totals[camera_id]:
            log_step(f"camera{camera_id}: {n}/{totals[camera_id]} images")

    stage_timings = {
        "download_s3_seconds": round(download_sec, 3),
        "render_topdown_seconds": round(render_sec, 3),
        "detect_stones_seconds": round(detect_sec, 3),
        "write_images_and_raw_json_seconds": round(save_sec, 3),
    }
    return records, stage_timings


def _resolve_base_stem(parsed_entry):
    """Extract the underlying image filename stem even for synthetic frames."""
    if parsed_entry.get("base_source_filename"):
        return parsed_entry["base_source_filename"]
    src_name = parsed_entry.get("source_filename") or ""
    return re.sub(r"_synth(?:_trailing)?_\d+$", "", src_name)


def build_validation_index(
    game_id, manifest, frame_records, parsed_frames, game_dir, timings
):
    """
    Map each chronological raw frame to the active parsed frame at or before
    that frame's timestamp. Before the first parsed shot, active_parsed is None.
    """
    valid_parsed = [
        p for p in (parsed_frames or [])
        if p.get("shot_num") not in (None, 0) and p.get("source_filename")
    ]
    valid_parsed.sort(key=lambda p: p.get("time", float("inf")))

    records_by_stem = {r["stem"]: r for r in frame_records}
    enriched_parsed = []
    for p in valid_parsed:
        src_name = p.get("source_filename", "")
        is_synthetic = bool(p.get("is_synthetic")) or ("_synth_" in src_name)
        base_stem = _resolve_base_stem(p)
        src = records_by_stem.get(base_stem)
        enriched_parsed.append({
            "end_num": p.get("end_num"),
            "shot_num": p.get("shot_num"),
            "time": p.get("time"),
            "camera": p.get("camera") or (src["camera"] if src else None),
            "is_synthetic": is_synthetic,
            "source_filename": src_name,
            "base_source_filename": base_stem,
            "clean_image": src["clean_image"] if src else None,
            "boxed_image": src["boxed_image"] if src else None,
            "raw_json": src["raw_json"] if src else None,
        })

    indexed_frames = []
    parsed_idx = 0
    active_parsed = None

    for frame in frame_records:
        frame_time = frame["time"]
        while (
            parsed_idx < len(enriched_parsed)
            and enriched_parsed[parsed_idx].get("time") is not None
            and enriched_parsed[parsed_idx]["time"] <= frame_time
        ):
            active_parsed = enriched_parsed[parsed_idx]
            parsed_idx += 1

        indexed_frames.append({
            **frame,
            "active_parsed": active_parsed,
        })

    index_payload = {
        "gameId": game_id,
        "sheet": manifest["sheet"],
        "window_start": manifest["window_start"],
        "total_frames": len(indexed_frames),
        "total_parsed_shots": len(enriched_parsed),
        "parsed_game_json": str(
            (game_dir / "parsed" / "json" / f"{game_id}.json").relative_to(game_dir)
        ),
        "timings": timings,
        "parsed_shots": enriched_parsed,
        "frames": indexed_frames,
    }

    index_path = game_dir / "validation_index.json"
    index_path.write_text(json.dumps(index_payload, indent=2))
    return index_path


def run_validation_prep(s3_client, game_id, max_images=None, upload=False):
    run_start_perf = time.perf_counter()
    run_started_at = now_stamp()
    game_dir = OUTPUT_ROOT / game_id

    log_step(f"Starting validation prep for {game_id}")

    t0 = time.perf_counter()
    reset_game_dir(game_dir)
    reset_sec = time.perf_counter() - t0
    log_step(f"Reset output folder in {format_duration(reset_sec)}: {game_dir}")

    t0 = time.perf_counter()
    manifest = build_manifest_for_game(s3_client, game_id)
    manifest_sec = time.perf_counter() - t0
    total = sum(len(keys) for keys in manifest["images"].values())
    log_step(
        f"Built manifest ({total} total images) in {format_duration(manifest_sec)}"
    )

    t0 = time.perf_counter()
    log_step("Downloading images, rendering top-down views, and detecting stones...")
    frame_records, frame_timings = process_game_frames(
        s3_client=s3_client,
        manifest=manifest,
        game_dir=game_dir,
        max_images=max_images,
    )
    frame_loop_sec = time.perf_counter() - t0
    log_step(f"Completed frame processing in {format_duration(frame_loop_sec)}")

    t0 = time.perf_counter()
    log_step("Running parse_curling_frames...")
    parsed_frames = parse.parse_curling_frames(
        input_dir=str(game_dir / "raw"),
        output_dir=str(game_dir / "parsed"),
        sheet_num=SHEET_NUMBER[manifest["sheet"]],
        yolo_tolerance=STONE_TOLERANCE_PX,
        game_id=game_id,
        save_individual_frames=False,
        send_to_api=upload,
        position_origin_px=tee_pixel_origin(cc.VIEWS[VIEW]),
    )
    parse_sec = time.perf_counter() - t0
    log_step(f"Completed parse_curling_frames in {format_duration(parse_sec)}")

    t0 = time.perf_counter()
    total_sec = time.perf_counter() - run_start_perf
    timings = {
        "started_at": run_started_at,
        "completed_at": now_stamp(),
        "reset_dir_seconds": round(reset_sec, 3),
        "build_manifest_seconds": round(manifest_sec, 3),
        **frame_timings,
        "frame_loop_total_seconds": round(frame_loop_sec, 3),
        "parse_curling_frames_seconds": round(parse_sec, 3),
        "total_run_seconds": round(total_sec, 3),
    }
    index_path = build_validation_index(
        game_id=game_id,
        manifest=manifest,
        frame_records=frame_records,
        parsed_frames=parsed_frames,
        game_dir=game_dir,
        timings=timings,
    )
    index_sec = time.perf_counter() - t0
    timings["build_validation_index_seconds"] = round(index_sec, 3)
    timings["total_run_seconds"] = round(time.perf_counter() - run_start_perf, 3)
    index_path.write_text(
        json.dumps(
            {**json.loads(index_path.read_text()), "timings": timings},
            indent=2,
        )
    )

    log_step(f"Wrote validation index in {format_duration(index_sec)}: {index_path}")
    log_step("=== Timing Summary ===")
    for key, val in timings.items():
        if isinstance(val, (int, float)):
            log_step(f"  {key}: {format_duration(val)}")
        else:
            log_step(f"  {key}: {val}")

    return index_path


# ==============================================================================
# LOCAL VALIDATION VIEWER UI (HTTP SERVER + SINGLE-PAGE APP)
# ==============================================================================

VIEWER_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Curling CV Validation Viewer</title>
  <style>
    :root {
      --bg: #0f172a;
      --panel: #1e293b;
      --border: #334155;
      --text: #f8fafc;
      --muted: #94a3b8;
      --accent: #38bdf8;
      --accent-hover: #0284c7;
      --synth: #f59e0b;
      --real: #10b981;
    }
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      background: var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      height: 100vh;
      display: flex;
      flex-direction: column;
      overflow: hidden;
    }
    header {
      background: var(--panel);
      border-bottom: 1px solid var(--border);
      padding: 10px 18px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 16px;
      flex-shrink: 0;
    }
    .title-group {
      display: flex;
      align-items: center;
      gap: 12px;
    }
    .title-group h1 {
      font-size: 16px;
      font-weight: 600;
      letter-spacing: 0.3px;
    }
    .badge {
      font-size: 12px;
      padding: 3px 8px;
      border-radius: 999px;
      background: #0f172a;
      border: 1px solid var(--border);
      color: var(--accent);
      font-weight: 600;
    }
    .controls-bar {
      display: flex;
      align-items: center;
      gap: 12px;
    }
    .expected-hud {
      display: flex;
      align-items: center;
      gap: 8px;
      background: #0f172a;
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 4px 10px;
      font-size: 12px;
    }
    .expected-hud label {
      color: var(--muted);
      font-weight: 600;
      text-transform: uppercase;
      font-size: 10px;
      letter-spacing: 0.4px;
    }
    .expected-hud select {
      background: var(--panel);
      color: var(--text);
      border: 1px solid #475569;
      border-radius: 5px;
      padding: 3px 6px;
      font-size: 12px;
      font-weight: 600;
    }
    .color-pill {
      padding: 3px 8px;
      border-radius: 999px;
      font-weight: 700;
      font-size: 11px;
      border: 1px solid transparent;
      cursor: pointer;
    }
    .color-pill.green {
      background: rgba(16, 185, 129, 0.18);
      color: #34d399;
      border-color: rgba(16, 185, 129, 0.45);
    }
    .color-pill.yellow {
      background: rgba(250, 204, 21, 0.18);
      color: #fde047;
      border-color: rgba(250, 204, 21, 0.45);
    }
    .expected-shot-val {
      min-width: 58px;
      text-align: center;
      font-weight: 700;
      font-size: 13px;
      font-variant-numeric: tabular-nums;
    }
    .btn-sm {
      padding: 3px 8px;
      font-size: 12px;
    }
    button {
      background: #334155;
      color: var(--text);
      border: 1px solid #475569;
      padding: 6px 12px;
      border-radius: 6px;
      font-size: 13px;
      font-weight: 500;
      cursor: pointer;
      transition: background 0.15s;
    }
    button:hover:not(:disabled) { background: #475569; }
    button:disabled { opacity: 0.4; cursor: not-allowed; }
    button.active-toggle {
      background: var(--accent);
      color: #0f172a;
      border-color: var(--accent);
      font-weight: 700;
    }
    main {
      flex: 1;
      display: grid;
      grid-template-columns: 1fr 1fr 1fr;
      gap: 12px;
      padding: 12px;
      min-height: 0;
    }
    .pane {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 10px;
      display: flex;
      flex-direction: column;
      min-height: 0;
      overflow: hidden;
    }
    .pane.parsed-pane {
      border-color: #38bdf866;
    }
    .pane-header {
      padding: 10px 14px;
      border-bottom: 1px solid var(--border);
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      background: #162032;
      flex-shrink: 0;
    }
    .pane-title {
      font-size: 14px;
      font-weight: 600;
    }
    .pane-nav {
      display: flex;
      align-items: center;
      gap: 6px;
    }
    .counter {
      font-size: 12px;
      color: var(--muted);
      min-width: 68px;
      text-align: center;
      font-variant-numeric: tabular-nums;
    }
    .img-stage {
      flex: 1;
      display: flex;
      align-items: center;
      justify-content: center;
      background: #090d16;
      padding: 8px;
      min-height: 0;
      position: relative;
    }
    .img-stage img {
      max-width: 100%;
      max-height: 100%;
      object-fit: contain;
      border-radius: 4px;
    }
    .empty-state {
      color: var(--muted);
      font-size: 13px;
      text-align: center;
      padding: 20px;
    }
    .meta-footer {
      padding: 10px 14px;
      border-top: 1px solid var(--border);
      background: #162032;
      display: grid;
      grid-template-columns: repeat(4, 1fr);
      gap: 6px;
      font-size: 12px;
      flex-shrink: 0;
    }
    .meta-item {
      display: flex;
      flex-direction: column;
      gap: 2px;
    }
    .meta-label {
      color: var(--muted);
      font-size: 10px;
      text-transform: uppercase;
      letter-spacing: 0.5px;
    }
    .meta-value {
      font-weight: 600;
      font-variant-numeric: tabular-nums;
    }
    .tag-synth {
      color: var(--synth);
    }
    .tag-real {
      color: var(--real);
    }
    .scrubber-bar {
      background: var(--panel);
      border-top: 1px solid var(--border);
      padding: 8px 18px;
      display: flex;
      align-items: center;
      gap: 14px;
      font-size: 12px;
      color: var(--muted);
      flex-shrink: 0;
    }
    input[type="range"] {
      flex: 1;
      accent-color: var(--accent);
      cursor: pointer;
    }
  </style>
</head>
<body>
  <header>
    <div class="title-group">
      <h1>Validation Viewer</h1>
      <span id="gameBadge" class="badge">Loading...</span>
      <span id="sheetBadge" class="badge">Sheet -</span>
    </div>
    <div class="expected-hud" title="Session-only expected shot tracker keyed by raw camera pair (wiped when server exits)">
      <label for="expEndSelect">End</label>
      <select id="expEndSelect"></select>
      <button id="expShotDownBtn" class="btn-sm" title="Decrease expected shot (1-16) and flip color">-</button>
      <span id="expShotReadout" class="expected-shot-val">Shot 1</span>
      <button id="expColorBadge" type="button" class="color-pill green" title="Click to flip color for this shot">Green</button>
      <button id="expShotUpBtn" class="btn-sm" title="Increase expected shot (1-16) and flip color">+</button>
    </div>

    <div class="controls-bar">
      <button id="toggleBoxedBtn" class="active-toggle" title="Shortcut: B">Mode: Boxed</button>
      <div style="width: 1px; height: 20px; background: var(--border);"></div>
      <button id="rawPrevBtn" title="Shortcut: Left Arrow">← Prev Raw Pair</button>
      <span id="rawStepCounter" class="counter">0 / 0</span>
      <button id="rawNextBtn" title="Shortcut: Right Arrow">Next Raw Pair →</button>
    </div>
  </header>

  <main>
    <!-- LEFT PANE: PARSED SHOT -->
    <section class="pane parsed-pane">
      <div class="pane-header">
        <span class="pane-title">Parsed Shot Frame</span>
        <div class="pane-nav">
          <button id="parsedPrevBtn" title="Shortcut: [">← Prev Shot</button>
          <span id="parsedCounter" class="counter">0 / 0</span>
          <button id="parsedNextBtn" title="Shortcut: ]">Next Shot →</button>
        </div>
      </div>
      <div class="img-stage">
        <img id="parsedImg" alt="Parsed frame" style="display:none;" />
        <div id="parsedEmpty" class="empty-state">No parsed shot active yet (before Shot 1)</div>
      </div>
      <div class="meta-footer">
        <div class="meta-item">
          <span class="meta-label">Source</span>
          <span id="parsedSynth" class="meta-value">-</span>
        </div>
        <div class="meta-item">
          <span class="meta-label">End</span>
          <span id="parsedEnd" class="meta-value">-</span>
        </div>
        <div class="meta-item">
          <span class="meta-label">Shot</span>
          <span id="parsedShot" class="meta-value">-</span>
        </div>
        <div class="meta-item">
          <span class="meta-label">Time</span>
          <span id="parsedTime" class="meta-value">-</span>
        </div>
      </div>
    </section>

    <!-- MIDDLE PANE: CAMERA A -->
    <section class="pane">
      <div class="pane-header">
        <span id="cam1Title" class="pane-title">Camera 1</span>
        <span id="cam1Sub" class="counter">-</span>
      </div>
      <div class="img-stage">
        <img id="cam1Img" alt="Camera A frame" style="display:none;" />
        <div id="cam1Empty" class="empty-state">No image</div>
      </div>
      <div class="meta-footer">
        <div class="meta-item">
          <span class="meta-label">Source</span>
          <span id="cam1Synth" class="meta-value tag-real">Raw</span>
        </div>
        <div class="meta-item">
          <span class="meta-label">Active End</span>
          <span id="cam1End" class="meta-value">-</span>
        </div>
        <div class="meta-item">
          <span class="meta-label">Active Shot</span>
          <span id="cam1Shot" class="meta-value">-</span>
        </div>
        <div class="meta-item">
          <span class="meta-label">Time</span>
          <span id="cam1Time" class="meta-value">-</span>
        </div>
      </div>
    </section>

    <!-- RIGHT PANE: CAMERA B -->
    <section class="pane">
      <div class="pane-header">
        <span id="cam2Title" class="pane-title">Camera 2</span>
        <span id="cam2Sub" class="counter">-</span>
      </div>
      <div class="img-stage">
        <img id="cam2Img" alt="Camera B frame" style="display:none;" />
        <div id="cam2Empty" class="empty-state">No image</div>
      </div>
      <div class="meta-footer">
        <div class="meta-item">
          <span class="meta-label">Source</span>
          <span id="cam2Synth" class="meta-value tag-real">Raw</span>
        </div>
        <div class="meta-item">
          <span class="meta-label">Active End</span>
          <span id="cam2End" class="meta-value">-</span>
        </div>
        <div class="meta-item">
          <span class="meta-label">Active Shot</span>
          <span id="cam2Shot" class="meta-value">-</span>
        </div>
        <div class="meta-item">
          <span class="meta-label">Time</span>
          <span id="cam2Time" class="meta-value">-</span>
        </div>
      </div>
    </section>
  </main>

  <div class="scrubber-bar">
    <span>Timeline Scrubber</span>
    <input id="timelineSlider" type="range" min="0" max="0" value="0" />
    <span>Shortcuts: ←/→ Raw Step · [/] Parsed Shot · B Toggle Boxed/Raw</span>
  </div>

  <script>
    let data = null;
    let showBoxed = true;
    let camIds = [];
    let camFrames = {};      // { camId: [frame, ...] }
    let timelineSteps = [];  // Chronological paired indices: [{ time, idxA, idxB }, ...]
    let currentStepIdx = 0;
    let expectedState = { pairs: {} };
    let expEnd = 1;
    let expShot = 1;
    let expColor = "green";
    let lastPairKey = null;

    function formatTime(sec) {
      if (sec === null || sec === undefined) return "-";
      const sign = sec < 0 ? "-" : "";
      const abs = Math.abs(sec);
      const mins = Math.floor(abs / 60);
      const rem = (abs % 60).toFixed(1).padStart(4, "0");
      return `${sign}${mins}:${rem} (${sec.toFixed(1)}s)`;
    }

    function closestFrameIndex(frames, targetTime) {
      if (!frames || frames.length === 0) return -1;
      let bestIdx = 0;
      let bestDiff = Math.abs(frames[0].time - targetTime);
      for (let i = 1; i < frames.length; i++) {
        const diff = Math.abs(frames[i].time - targetTime);
        if (diff < bestDiff) {
          bestDiff = diff;
          bestIdx = i;
        }
      }
      return bestIdx;
    }

    /**
     * Build chronological paired steps so every click advances along the master
     * timeline and keeps Camera A and Camera B matched as closely in time as possible,
     * even when cameras alternate every 6s or have uneven counts.
     */
    function buildChronologicalPairs(frames) {
      const grouped = {};
      for (const f of frames) {
        if (!grouped[f.camera]) grouped[f.camera] = [];
        grouped[f.camera].push(f);
      }
      camIds = Object.keys(grouped).map(Number).sort((a, b) => a - b);
      for (const id of camIds) {
        grouped[id].sort((a, b) => a.time - b.time);
      }
      camFrames = grouped;

      const listA = grouped[camIds[0]] || [];
      const listB = grouped[camIds[1]] || [];

      if (listA.length === 0 && listB.length === 0) return [];
      if (listB.length === 0) {
        return listA.map((f, i) => ({ time: f.time, idxA: i, idxB: -1 }));
      }
      if (listA.length === 0) {
        return listB.map((f, i) => ({ time: f.time, idxA: -1, idxB: i }));
      }

      // Walk chronologically across all timestamps, snapping each camera to its
      // closest frame in time (and deduplicating identical (idxA, idxB) pairs).
      const allTimes = Array.from(
        new Set([...listA.map(f => f.time), ...listB.map(f => f.time)])
      ).sort((a, b) => a - b);

      const steps = [];
      for (const t of allTimes) {
        const idxA = closestFrameIndex(listA, t);
        const idxB = closestFrameIndex(listB, t);
        const prev = steps[steps.length - 1];
        if (!prev || prev.idxA !== idxA || prev.idxB !== idxB) {
          steps.push({ time: t, idxA, idxB });
        }
      }
      return steps;
    }

    function clampShot(n) {
      const v = Number(n);
      if (!Number.isFinite(v)) return 1;
      return Math.max(1, Math.min(16, Math.round(v)));
    }

    function flipColor(c) {
      return c === "yellow" ? "green" : "yellow";
    }

    function getPairKey(frameA, frameB) {
      const a = frameA?.stem || "";
      const b = frameB?.stem || "";
      if (!a && !b) return null;
      return `${a}::${b}`;
    }

    async function syncPairExpected(pairKey, entry) {
      if (!pairKey) return;
      try {
        const resp = await fetch("/api/expected_shots", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ pairs: { [pairKey]: entry } }),
        });
        if (resp.ok) {
          expectedState = await resp.json();
        }
      } catch (err) {
        console.warn("Failed to sync expected shots:", err);
      }
    }

    function populateEndSelect() {
      const sel = document.getElementById("expEndSelect");
      const ends = new Set([0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10]);
      for (const s of (data?.parsed_shots || [])) {
        if (s.end_num != null) ends.add(Number(s.end_num));
      }
      for (const entry of Object.values(expectedState.pairs || {})) {
        if (entry && entry.end != null) ends.add(Number(entry.end));
      }
      const sorted = Array.from(ends).sort((a, b) => a - b);
      sel.innerHTML = sorted.map(e => `<option value="${e}">End ${e}</option>`).join("");
      sel.value = String(expEnd);
    }

    function renderExpectedHud(frameA, frameB) {
      const pKey = getPairKey(frameA, frameB);
      if (pKey !== lastPairKey) {
        lastPairKey = pKey;
        const saved = pKey ? expectedState.pairs?.[pKey] : null;
        if (saved) {
          if (saved.end != null) expEnd = Number(saved.end);
          if (saved.shot != null) expShot = clampShot(saved.shot);
          if (saved.color === "green" || saved.color === "yellow") expColor = saved.color;
        }
      }

      populateEndSelect();
      document.getElementById("expShotReadout").textContent = `Shot ${expShot}`;

      const badge = document.getElementById("expColorBadge");
      badge.textContent = expColor === "yellow" ? "Yellow" : "Green";
      badge.className = `color-pill ${expColor}`;

      document.getElementById("expShotDownBtn").disabled = expShot <= 1;
      document.getElementById("expShotUpBtn").disabled = expShot >= 16;
    }

    function getActiveParsedAtTime(t) {
      const shots = data.parsed_shots || [];
      let activeIdx = -1;
      for (let i = 0; i < shots.length; i++) {
        if (shots[i].time !== null && shots[i].time <= t) {
          activeIdx = i;
        } else {
          break;
        }
      }
      return activeIdx;
    }

    function setImgElement(imgEl, emptyEl, frameObj) {
      if (!frameObj) {
        imgEl.style.display = "none";
        emptyEl.style.display = "block";
        return;
      }
      const relPath = showBoxed ? frameObj.boxed_image : frameObj.clean_image;
      if (!relPath) {
        imgEl.style.display = "none";
        emptyEl.style.display = "block";
        return;
      }
      imgEl.src = "/" + relPath;
      imgEl.style.display = "block";
      emptyEl.style.display = "none";
    }

    function render() {
      if (!data || timelineSteps.length === 0) return;

      const step = timelineSteps[currentStepIdx];
      const listA = camFrames[camIds[0]] || [];
      const listB = camFrames[camIds[1]] || [];
      const frameA = step.idxA >= 0 ? listA[step.idxA] : null;
      const frameB = step.idxB >= 0 ? listB[step.idxB] : null;

      // Master reference time for active parsed shot is the latest of the paired pair
      const pairTime = Math.max(
        frameA ? frameA.time : -Infinity,
        frameB ? frameB.time : -Infinity
      );

      const parsedShots = data.parsed_shots || [];
      const activeParsedIdx = getActiveParsedAtTime(pairTime);
      const activeParsed = activeParsedIdx >= 0 ? parsedShots[activeParsedIdx] : null;
      renderExpectedHud(frameA, frameB);

      // Update Top Controls
      document.getElementById("rawStepCounter").textContent =
        `${currentStepIdx + 1} / ${timelineSteps.length}`;
      document.getElementById("rawPrevBtn").disabled = currentStepIdx <= 0;
      document.getElementById("rawNextBtn").disabled = currentStepIdx >= timelineSteps.length - 1;
      document.getElementById("timelineSlider").value = currentStepIdx;

      const toggleBtn = document.getElementById("toggleBoxedBtn");
      toggleBtn.textContent = showBoxed ? "Mode: Boxed" : "Mode: Raw";
      toggleBtn.classList.toggle("active-toggle", showBoxed);

      // Update Left Pane (Parsed)
      document.getElementById("parsedCounter").textContent =
        `${activeParsedIdx >= 0 ? activeParsedIdx + 1 : 0} / ${parsedShots.length}`;
      document.getElementById("parsedPrevBtn").disabled = activeParsedIdx <= 0;
      document.getElementById("parsedNextBtn").disabled = activeParsedIdx >= parsedShots.length - 1;

      setImgElement(
        document.getElementById("parsedImg"),
        document.getElementById("parsedEmpty"),
        activeParsed
      );

      if (activeParsed) {
        const synthEl = document.getElementById("parsedSynth");
        if (activeParsed.is_synthetic) {
          synthEl.textContent = "Synthetic";
          synthEl.className = "meta-value tag-synth";
        } else {
          synthEl.textContent = `Real (Cam ${activeParsed.camera ?? "-"})`;
          synthEl.className = "meta-value tag-real";
        }
        document.getElementById("parsedEnd").textContent = activeParsed.end_num ?? "-";
        document.getElementById("parsedShot").textContent = activeParsed.shot_num ?? "-";
        document.getElementById("parsedTime").textContent = formatTime(activeParsed.time);
      } else {
        document.getElementById("parsedSynth").textContent = "-";
        document.getElementById("parsedSynth").className = "meta-value";
        document.getElementById("parsedEnd").textContent = "-";
        document.getElementById("parsedShot").textContent = "-";
        document.getElementById("parsedTime").textContent = "-";
      }

      // Update Middle Pane (Camera A)
      document.getElementById("cam1Title").textContent =
        camIds[0] !== undefined ? `Camera ${camIds[0]}` : "Camera A";
      document.getElementById("cam1Sub").textContent =
        frameA ? `Frame ${step.idxA + 1} / ${listA.length}` : "-";
      setImgElement(
        document.getElementById("cam1Img"),
        document.getElementById("cam1Empty"),
        frameA
      );
      document.getElementById("cam1Synth").textContent = "Real (Raw)";
      document.getElementById("cam1End").textContent = activeParsed ? activeParsed.end_num : "Pre-game";
      document.getElementById("cam1Shot").textContent = activeParsed ? activeParsed.shot_num : "0";
      document.getElementById("cam1Time").textContent = frameA ? formatTime(frameA.time) : "-";

      // Update Right Pane (Camera B)
      document.getElementById("cam2Title").textContent =
        camIds[1] !== undefined ? `Camera ${camIds[1]}` : "Camera B";
      document.getElementById("cam2Sub").textContent =
        frameB ? `Frame ${step.idxB + 1} / ${listB.length}` : "-";
      setImgElement(
        document.getElementById("cam2Img"),
        document.getElementById("cam2Empty"),
        frameB
      );
      document.getElementById("cam2Synth").textContent = "Real (Raw)";
      document.getElementById("cam2End").textContent = activeParsed ? activeParsed.end_num : "Pre-game";
      document.getElementById("cam2Shot").textContent = activeParsed ? activeParsed.shot_num : "0";
      document.getElementById("cam2Time").textContent = frameB ? formatTime(frameB.time) : "-";
    }

    function jumpToParsedShot(targetParsedIdx) {
      const shots = data.parsed_shots || [];
      if (targetParsedIdx < 0 || targetParsedIdx >= shots.length) return;
      const targetTime = shots[targetParsedIdx].time;

      // Find the timeline step whose pairTime is >= targetTime and closest to targetTime
      let bestStep = 0;
      let bestDiff = Infinity;
      for (let i = 0; i < timelineSteps.length; i++) {
        const s = timelineSteps[i];
        const fA = s.idxA >= 0 ? camFrames[camIds[0]][s.idxA] : null;
        const fB = s.idxB >= 0 ? camFrames[camIds[1]][s.idxB] : null;
        const pTime = Math.max(fA ? fA.time : -Infinity, fB ? fB.time : -Infinity);
        if (pTime >= targetTime && (pTime - targetTime) < bestDiff) {
          bestDiff = pTime - targetTime;
          bestStep = i;
        }
      }
      currentStepIdx = bestStep;
      render();
    }

    async function init() {
      const [resp, expResp] = await Promise.all([
        fetch("/validation_index.json"),
        fetch("/api/expected_shots"),
      ]);
      data = await resp.json();
      if (expResp.ok) {
        expectedState = await expResp.json();
      }

      document.getElementById("gameBadge").textContent = data.gameId || "Unknown Game";
      document.getElementById("sheetBadge").textContent = `Sheet ${data.sheet || "-"}`;

      timelineSteps = buildChronologicalPairs(data.frames || []);
      const slider = document.getElementById("timelineSlider");
      slider.max = Math.max(0, timelineSteps.length - 1);

      document.getElementById("toggleBoxedBtn").addEventListener("click", () => {
        showBoxed = !showBoxed;
        render();
      });

      function getCurrentPair() {
        const step = timelineSteps[currentStepIdx];
        const fA = step && step.idxA >= 0 ? (camFrames[camIds[0]] || [])[step.idxA] : null;
        const fB = step && step.idxB >= 0 ? (camFrames[camIds[1]] || [])[step.idxB] : null;
        return { fA, fB, pKey: getPairKey(fA, fB) };
      }

      document.getElementById("expEndSelect").addEventListener("change", async (e) => {
        expEnd = Number(e.target.value);
        if (!Number.isFinite(expEnd)) expEnd = 1;
        const { pKey } = getCurrentPair();
        if (pKey) {
          await syncPairExpected(pKey, { end: expEnd, shot: expShot, color: expColor });
        }
        render();
      });

      document.getElementById("expColorBadge").addEventListener("click", async () => {
        expColor = flipColor(expColor);
        const { pKey } = getCurrentPair();
        if (pKey) {
          await syncPairExpected(pKey, { end: expEnd, shot: expShot, color: expColor });
        }
        render();
      });

      document.getElementById("expShotDownBtn").addEventListener("click", async () => {
        if (expShot <= 1) return;
        expShot = clampShot(expShot - 1);
        expColor = flipColor(expColor);
        const { pKey } = getCurrentPair();
        if (pKey) {
          await syncPairExpected(pKey, { end: expEnd, shot: expShot, color: expColor });
        }
        render();
      });

      document.getElementById("expShotUpBtn").addEventListener("click", async () => {
        if (expShot >= 16) return;
        expShot = clampShot(expShot + 1);
        expColor = flipColor(expColor);
        const { pKey } = getCurrentPair();
        if (pKey) {
          await syncPairExpected(pKey, { end: expEnd, shot: expShot, color: expColor });
        }
        render();
      });

      document.getElementById("rawPrevBtn").addEventListener("click", () => {
        if (currentStepIdx > 0) { currentStepIdx--; render(); }
      });

      document.getElementById("rawNextBtn").addEventListener("click", () => {
        if (currentStepIdx < timelineSteps.length - 1) { currentStepIdx++; render(); }
      });

      document.getElementById("parsedPrevBtn").addEventListener("click", () => {
        const step = timelineSteps[currentStepIdx];
        const fA = step.idxA >= 0 ? camFrames[camIds[0]][step.idxA] : null;
        const fB = step.idxB >= 0 ? camFrames[camIds[1]][step.idxB] : null;
        const pairTime = Math.max(fA ? fA.time : -Infinity, fB ? fB.time : -Infinity);
        const curParsedIdx = getActiveParsedAtTime(pairTime);
        if (curParsedIdx > 0) jumpToParsedShot(curParsedIdx - 1);
      });

      document.getElementById("parsedNextBtn").addEventListener("click", () => {
        const step = timelineSteps[currentStepIdx];
        const fA = step.idxA >= 0 ? camFrames[camIds[0]][step.idxA] : null;
        const fB = step.idxB >= 0 ? camFrames[camIds[1]][step.idxB] : null;
        const pairTime = Math.max(fA ? fA.time : -Infinity, fB ? fB.time : -Infinity);
        const curParsedIdx = getActiveParsedAtTime(pairTime);
        jumpToParsedShot(curParsedIdx + 1);
      });

      slider.addEventListener("input", (e) => {
        currentStepIdx = Number(e.target.value);
        render();
      });

      document.addEventListener("keydown", (e) => {
        if (e.key === "ArrowLeft") {
          document.getElementById("rawPrevBtn").click();
        } else if (e.key === "ArrowRight") {
          document.getElementById("rawNextBtn").click();
        } else if (e.key === "[") {
          document.getElementById("parsedPrevBtn").click();
        } else if (e.key === "]") {
          document.getElementById("parsedNextBtn").click();
        } else if (e.key.toLowerCase() === "b") {
          document.getElementById("toggleBoxedBtn").click();
        }
      });

      render();
    }

    init();
  </script>
</body>
</html>
"""


class ValidationUIHandler(BaseHTTPRequestHandler):
    def __init__(self, *args, game_dir: Path, expected_state: dict, **kwargs):
        self.game_dir = game_dir.resolve()
        self.expected_state = expected_state
        super().__init__(*args, **kwargs)


    def do_POST(self):
        parsed_url = urllib.parse.urlparse(self.path)
        rel_path = parsed_url.path.lstrip("/")
        if rel_path != "api/expected_shots":
            self.send_error(404, "Not found")
            return

        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            self.send_error(400, "Invalid JSON")
            return

        for pair_key, entry in (payload.get("pairs") or {}).items():
            if not isinstance(entry, dict):
                continue
            existing = self.expected_state["pairs"].get(str(pair_key), {})
            end_val = entry.get("end", existing.get("end", 1))
            shot_val = max(1, min(16, int(entry.get("shot", existing.get("shot", 1)))))
            color_val = entry.get("color", existing.get("color", "green"))
            if color_val not in ("green", "yellow"):
                color_val = "green"
            self.expected_state["pairs"][str(pair_key)] = {
                "end": int(end_val),
                "shot": shot_val,
                "color": color_val,
            }

        body = json.dumps(self.expected_state).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        # Suppress noisy per-image HTTP request logs
        pass

    def do_GET(self):
        parsed_url = urllib.parse.urlparse(self.path)
        rel_path = parsed_url.path.lstrip("/")

        if rel_path == "" or rel_path == "index.html":
            body = VIEWER_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if rel_path == "api/expected_shots":
            body = json.dumps(self.expected_state).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        # Serve static assets (validation_index.json, images/clean/*.png, images/boxed/*.png)
        target_path = (self.game_dir / rel_path).resolve()
        if not str(target_path).startswith(str(self.game_dir)) or not target_path.is_file():
            self.send_error(404, "File not found")
            return

        content_type, _ = mimetypes.guess_type(str(target_path))
        content_type = content_type or "application/octet-stream"
        data = target_path.read_bytes()

        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def launch_validation_ui(game_id, port=8080, open_browser=True):
    game_dir = OUTPUT_ROOT / game_id
    index_path = game_dir / "validation_index.json"

    if not index_path.exists():
        raise FileNotFoundError(
            f"No validation data found at '{index_path}'. "
            f"Run with --run first: python cv/testing/validation.py {game_id} --run"
        )

    expected_state = {"pairs": {}}
    handler = functools.partial(
        ValidationUIHandler, game_dir=game_dir, expected_state=expected_state
    )
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    url = f"http://localhost:{port}"

    log_step(f"Serving validation UI for '{game_id}' at {url}")
    log_step("Press Ctrl+C to stop the server.")

    if open_browser:
        webbrowser.open(url)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log_step("Shutting down validation UI server.")
    finally:
        server.server_close()


def main():
    parser = argparse.ArgumentParser(
        description="Run the CV/parsing validation pipeline and/or launch the localhost comparison UI."
    )
    parser.add_argument("game_id", help="Target gameId, e.g. 2026-10-26-1830-A")
    parser.add_argument(
        "--run",
        "--pipeline",
        dest="run_pipeline",
        action="store_true",
        help="Run the S3 download, CV detection, and parsing pipeline (overwrites existing data for this game)",
    )
    parser.add_argument(
        "--ui",
        action="store_true",
        help="Launch the local 3-pane comparison UI on localhost",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8080,
        help="Port to host the validation UI on (default: 8080)",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Do not automatically open a browser tab when starting --ui",
    )
    parser.add_argument(
        "--max-images",
        type=int,
        help="Optional cap on images per camera when using --run",
    )
    parser.add_argument(
        "--upload",
        action="store_true",
        help="Also upload parsed game JSON to the storage API when using --run",
    )
    args = parser.parse_args()

    # Default to launching the UI if neither --run nor --ui was explicitly passed
    if not args.run_pipeline and not args.ui:
        args.ui = True

    if args.run_pipeline:
        s3_client = make_s3_client()
        run_validation_prep(
            s3_client=s3_client,
            game_id=args.game_id,
            max_images=args.max_images,
            upload=args.upload,
        )

    if args.ui:
        launch_validation_ui(
            game_id=args.game_id,
            port=args.port,
            open_browser=not args.no_browser,
        )

    return 0


if __name__ == "__main__":
    sys.exit(main())