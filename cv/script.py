"""
Runs the whole CV pipeline for the games in progress at one time and builds each game's JSON.

Run from the repo root, so the .env file is found:

    python cv/script.py 2026-10-26T18:00                   # build the game JSON files
    python cv/script.py 2026-10-26T18:00 --sheet A         # one sheet only
    python cv/script.py 2026-10-26T18:00 --max-images 20   # quick test: first 20 images per camera
    python cv/script.py 2026-10-26T18:00 --upload          # also PUT each game JSON to the storage API
    python cv/script.py 2026-10-26T18:00 --display         # browse parsed images

A time without an offset is Denver time. Nothing is uploaded unless --upload is given.

For each game:
    1. games.get_games_at           games in progress at the query time (draw API)
    2. build_manifests              the game's image names, per camera (league bucket)
    3. frame_loader.load_image      download each image
    4. render_topdown + detect_stones: render each image, then detect stone colors and positions
    5. wide-view pixels             keep detected positions in rendered-image pixels for parsing
    6. parse.parse_curling_frames   pick one frame per shot, number ends/shots, and rotate tee-relative positions for the website
    7. parse.send_game_json_to_api  upload (only with --upload)

Output: parsed_curling_data/<gameId>/json/<gameId>.json. The per-image frames that feed the
parser are kept in raw_curling_data/<gameId>/json/ so a run can be inspected. Game JSON positions
are tee-relative wide-view pixel offsets rotated to put the house at the top; the website scales
them for its SVG. Both folders are already in .gitignore.
"""

import argparse
import cv2
import json
import sys
import traceback
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent

# build_manifests.py and frame_loader.py import each other by plain name
# ("from frame_loader import ..."), so their folder has to be on the path.
sys.path.insert(0, str(HERE / "pipeline"))

import camera_calibration_v2 as cc
import color_detection as color
import parse_stones as parse
from pipeline.build_manifests import build_manifest
from pipeline.frame_loader import DENVER, load_image, make_s3_client, parse_key
from pipeline.games import get_games_at

# The Roboflow images are wide; render that same view before detection.
VIEW = "wide"

# The draw API uses sheet letters; parse_stones uses sheet numbers
SHEET_NUMBER = {"A": 1, "B": 2, "C": 3, "D": 4, "E": 5, "F": 6}

# parse_stones compares positions directly, so this tolerance is in rendered-image pixels.
STONE_TOLERANCE_PX = 10


def tee_pixel_origin(view):
    """Return the tee's pixel coordinate in a top-down view."""
    return (
        -view.x_range_m[0] * view.px_per_m,
        view.y_range_m[1] * view.px_per_m,
    )


def build_manifest_for_game(s3_client, game_id):
    """
    Turn a gameId like '2026-10-26-1830-A' into that game's manifest.

    The gameId holds the date, scheduled start, and sheet, so ask the draw
    API what started at that time and keep the game on that sheet.
    """
    date_part, time_part, sheet = game_id.rsplit("-", 2)
    start = datetime.strptime(
        f"{date_part} {time_part}", "%Y-%m-%d %H%M"
    ).replace(tzinfo=DENVER)

    for game in get_games_at(start):
        if game["sheet"] == sheet and game["start"] == start:
            return build_manifest(s3_client, game)

    raise ValueError(f"No game found for gameId '{game_id}'")


def iter_topdown_frames(s3_client, manifest):
    """
    Yield image frames in time order across cameras, with each image rendered
    into the corrected top-down view used by the model.

    Each result contains the image key, camera number, seconds since the
    manifest window start, and the rendered BGR image.
    """
    window_start = datetime.fromisoformat(manifest["window_start"])

    entries = []
    for camera, keys in manifest["images"].items():
        camera_id = int(camera.removeprefix("camera"))
        for key in keys:
            parsed_key = parse_key(key)
            if parsed_key is None:
                raise ValueError(f"Invalid image key in manifest: {key!r}")
            _, taken_at = parsed_key
            entries.append((taken_at.replace(tzinfo=DENVER), camera_id, key))
    entries.sort()

    for taken_at, camera_id, key in entries:
        image = load_image(s3_client, key)
        topdown = cc.render_topdown(image, camera_id=camera_id, view=VIEW)
        yield {
            "key": key,
            "camera": camera_id,
            "time": (taken_at - window_start).total_seconds(),
            "image": topdown,
        }


def frames_for_game(s3, manifest, max_images=None):
    """
    Detect the stones in every image of one game (from build_manifest) and
    return a list of frames in the shape parse_stones expects:

        {"key": <image name>, "camera": 7, "time": <seconds since window start>,
     "stones": [{"color": "green", "position": [x_px, y_px]}, ...]}

    Positions are pixels in the rendered wide-view image.
    """
    frames = []
    selected_images = {
        camera: keys[:max_images] if max_images is not None else keys
        for camera, keys in manifest["images"].items()
    }
    selected_manifest = {**manifest, "images": selected_images}
    totals = {
        int(camera.removeprefix("camera")): len(keys)
        for camera, keys in selected_images.items()
    }
    processed = {camera_id: 0 for camera_id in totals}

    for frame in iter_topdown_frames(s3, selected_manifest):
        camera_id = frame["camera"]
        processed[camera_id] += 1
        detections = color.detect_stones(frame["image"])

        stones = []
        if detections:
            for detection in detections:
                stones.append({
                    "color": detection["color"],
                    "position": detection["point_px"],
                })

        frames.append({
            "key": frame["key"],
            "camera": camera_id,
            "time": frame["time"],
            "stones": stones,
            "detections": [
                {"color": detection["color"], "box": detection["box"]}
                for detection in detections
            ],
        })

        n = processed[camera_id]
        if n % 50 == 0 or n == totals[camera_id]:
            print(f"  camera{camera_id}: {n}/{totals[camera_id]} images")

    return frames


def write_frames(frames, game_id, raw_dir):
    """Save one JSON file per image in raw_dir/json (the folder layout parse_curling_frames reads)."""
    json_dir = raw_dir / "json"
    json_dir.mkdir(parents=True, exist_ok=True)
    for old in json_dir.glob("*.json"):
        old.unlink()  # clear frames left over from an earlier run of this game

    for f in frames:
        data = {
            "gameID": game_id,
            "camera": f["camera"],
            "time": f["time"],
            "stones": f["stones"],
            "detections": f["detections"],
        }
        with open(json_dir / f"{Path(f['key']).stem}.json", "w") as out:
            json.dump(data, out, indent=2)


def display_parsed_images(s3, game_id, frames, parsed_frames):
    """Browse parsed source images with clickable previous/next controls."""
    frames_by_name = {Path(frame["key"]).stem: frame for frame in frames}
    display_frames = []
    for parsed in parsed_frames or []:
        if parsed.get("shot_num") in (None, 0):
            continue
        source = frames_by_name.get(parsed.get("source_filename"))
        if source is not None:
            display_frames.append((parsed, source))

    if not display_frames:
        print(f"No parsed source images to display for {game_id}.")
        return

    window_name = f"Parsed shots - {game_id}"
    header_height = 76
    footer_height = 82
    index = [0]
    cached_index = None
    cached_image = None
    button_rects = {}

    def handle_click(event, x, y, flags, parameter):
        if event != cv2.EVENT_LBUTTONDOWN:
            return
        for name, (left, top, right, bottom) in button_rects.items():
            if left <= x <= right and top <= y <= bottom:
                if name == "previous":
                    index[0] = max(0, index[0] - 1)
                elif name == "next":
                    index[0] = min(len(display_frames) - 1, index[0] + 1)

    cv2.namedWindow(window_name, cv2.WINDOW_AUTOSIZE)
    cv2.setMouseCallback(window_name, handle_click)
    try:
        while True:
            if cached_index != index[0]:
                parsed, source = display_frames[index[0]]
                image = load_image(s3, source["key"])
                cached_image = cc.render_topdown(
                    image, camera_id=source["camera"], view=VIEW
                )
                for detection in parsed.get("detections", []):
                    box = detection.get("box")
                    if not box or len(box) != 4:
                        continue
                    x1, y1, x2, y2 = (round(value) for value in box)
                    color_name = detection.get("color", "unknown")
                    box_color = {
                        "green": (0, 200, 0),
                        "yellow": (0, 220, 255),
                    }.get(color_name, (255, 0, 255))
                    cv2.rectangle(
                        cached_image, (x1, y1), (x2, y2), box_color, 3,
                    )

                    label = color_name.title()
                    (label_width, label_height), baseline = cv2.getTextSize(
                        label, cv2.FONT_HERSHEY_SIMPLEX, 0.6, 2,
                    )
                    label_y = max(y1, label_height + baseline)
                    cv2.rectangle(
                        cached_image,
                        (x1, label_y - label_height - baseline),
                        (x1 + label_width + 8, label_y),
                        box_color,
                        -1,
                    )
                    text_color = (0, 0, 0) if color_name == "yellow" else (255, 255, 255)
                    cv2.putText(
                        cached_image, label, (x1 + 4, label_y - baseline),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.6, text_color, 2, cv2.LINE_AA,
                    )
                cached_index = index[0]

            height, width = cached_image.shape[:2]
            scale = min(1.0, 1280 / width, 820 / height)
            display_width = max(1, round(width * scale))
            display_height = max(1, round(height * scale))
            image = cv2.resize(
                cached_image,
                (display_width, display_height),
                interpolation=cv2.INTER_AREA if scale < 1 else cv2.INTER_LINEAR,
            )
            canvas = cv2.copyMakeBorder(
                image, header_height, footer_height, 0, 0,
                cv2.BORDER_CONSTANT, value=(32, 38, 48),
            )

            parsed, source = display_frames[index[0]]
            end_number = parsed["end_num"] + 1
            shot_number = parsed["shot_num"]
            cv2.putText(
                canvas,
                f"End {end_number}  |  Shot {shot_number}  |  Image {index[0] + 1}/{len(display_frames)}",
                (20, 32), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (245, 245, 245), 2,
                cv2.LINE_AA,
            )
            cv2.putText(
                canvas, f"Camera {source['camera']}  |  {source['key']}",
                (20, 60), cv2.FONT_HERSHEY_SIMPLEX, 0.48, (190, 200, 210), 1,
                cv2.LINE_AA,
            )

            button_y = header_height + display_height + 16
            button_height = 48
            button_width = min(180, max(120, display_width // 5))
            previous_rect = (16, button_y, 16 + button_width, button_y + button_height)
            next_rect = (
                display_width - 16 - button_width, button_y,
                display_width - 16, button_y + button_height,
            )
            button_rects.clear()
            button_rects["previous"] = previous_rect
            button_rects["next"] = next_rect

            for name, rect, enabled, label in (
                ("previous", previous_rect, index[0] > 0, "Previous"),
                ("next", next_rect, index[0] < len(display_frames) - 1, "Next"),
            ):
                color = (72, 92, 116) if enabled else (58, 62, 68)
                cv2.rectangle(canvas, rect[:2], rect[2:], color, -1)
                cv2.rectangle(canvas, rect[:2], rect[2:], (125, 135, 148), 1)
                text_size, _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.6, 1)
                text_x = rect[0] + (button_width - text_size[0]) // 2
                text_y = rect[1] + (button_height + text_size[1]) // 2
                cv2.putText(
                    canvas, label, (text_x, text_y), cv2.FONT_HERSHEY_SIMPLEX,
                    0.6, (245, 245, 245), 1, cv2.LINE_AA,
                )

            hint = "Click Previous/Next to browse  |  P/N keys also work  |  Esc to close"
            hint_size, _ = cv2.getTextSize(hint, cv2.FONT_HERSHEY_SIMPLEX, 0.45, 1)
            hint_x = max(16, (display_width - hint_size[0]) // 2)
            cv2.putText(
                canvas, hint, (hint_x, button_y + button_height // 2 + hint_size[1] // 2),
                cv2.FONT_HERSHEY_SIMPLEX, 0.45, (210, 215, 222), 1, cv2.LINE_AA,
            )
            cv2.imshow(window_name, canvas)

            key = cv2.waitKey(30) & 0xFF
            if key in (27, ord("q")):
                break
            if key in (ord("n"), ord("d")):
                index[0] = min(len(display_frames) - 1, index[0] + 1)
            elif key in (ord("p"), ord("a")):
                index[0] = max(0, index[0] - 1)
    finally:
        cv2.destroyWindow(window_name)


def run_game(s3, game, upload=False, max_images=None, display=False):
    """Build (and optionally upload) the game JSON for one game from games.get_games_at."""
    manifest = build_manifest(s3, game)
    game_id = manifest["gameId"]
    total = sum(len(keys) for keys in manifest["images"].values())
    print(f"\n=== {game_id}: {game['team1']} vs {game['team2']} ({total} images) ===")

    frames = frames_for_game(s3, manifest, max_images)

    raw_dir = REPO_ROOT / "raw_curling_data" / game_id
    parsed_dir = REPO_ROOT / "parsed_curling_data" / game_id
    write_frames(frames, game_id, raw_dir)

    parsed_frames = parse.parse_curling_frames(
        input_dir=str(raw_dir),
        output_dir=str(parsed_dir),
        sheet_num=SHEET_NUMBER[manifest["sheet"]],
        yolo_tolerance=STONE_TOLERANCE_PX,
        game_id=game_id,
        save_individual_frames=False,
        send_to_api=upload,
        position_origin_px=tee_pixel_origin(cc.VIEWS[VIEW]),
    )

    result = parsed_dir / "json" / f"{game_id}.json"
    if not result.exists():
        print(f"No game JSON was written for {game_id} (no frames?).")
        return None
    if display:
        display_parsed_images(s3, game_id, frames, parsed_frames)
    return result


def main():
    parser = argparse.ArgumentParser(description="Build the game JSON for the games in progress at a time.")
    parser.add_argument("time", help="query time, e.g. 2026-10-26T18:00 (no offset = Denver time)")
    parser.add_argument("--sheet", choices=sorted(SHEET_NUMBER), help="only this sheet")
    parser.add_argument("--max-images", type=int, help="only the first N images per camera (quick test)")
    parser.add_argument("--upload", action="store_true", help="PUT each game JSON to the storage API")
    parser.add_argument("--display", action="store_true", help="browse parsed images with end/shot labels")
    args = parser.parse_args()

    t = datetime.fromisoformat(args.time)
    if t.tzinfo is None:
        t = t.replace(tzinfo=DENVER)

    games = get_games_at(t)
    if args.sheet:
        games = [g for g in games if g["sheet"] == args.sheet]
    if not games:
        print("No games in progress at", t.isoformat())
        return 0

    s3 = make_s3_client()  # one client, reused for every image

    failed = 0
    for game in games:
        try:
            run_game(
                s3, game, upload=args.upload, max_images=args.max_images,
                display=args.display,
            )
        except Exception:
            failed += 1
            print(f"Game on sheet {game['sheet']} failed:", file=sys.stderr)
            traceback.print_exc()  # keep going so one bad game doesn't stop the rest

    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
