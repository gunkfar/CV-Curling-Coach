"""
Runs the whole CV pipeline for the games in progress at one time and builds each game's JSON.

Run from the repo root, so the .env file is found:

    python cv/script.py 2026-10-26T18:00                   # build the game JSON files
    python cv/script.py 2026-10-26T18:00 --sheet A         # one sheet only
    python cv/script.py 2026-10-26T18:00 --max-images 20   # quick test: first 20 images per camera
    python cv/script.py 2026-10-26T18:00 --upload          # also PUT each game JSON to the storage API

A time without an offset is Denver time. Nothing is uploaded unless --upload is given.

For each game:
    1. games.get_games_at           games in progress at the query time (draw API)
    2. build_manifests              the game's image names, per camera (league bucket)
    3. frame_loader.load_image      download each image
    4. render_topdown + detect_stones: render each image, then detect stone colors and positions
    5. wide-view pixels             keep detected stone positions in rendered-image pixels
    6. parse.parse_curling_frames   pick one frame per shot, number the ends and shots, build the game JSON
    7. parse.send_game_json_to_api  upload (only with --upload)

Output: parsed_curling_data/<gameId>/json/<gameId>.json. The per-image frames that feed the
parser are kept in raw_curling_data/<gameId>/json/ so a run can be inspected. Both folders
are already in .gitignore.
"""

import argparse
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
STONE_TOLERANCE_PX = 2.5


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
        data = {"gameID": game_id, "camera": f["camera"], "time": f["time"], "stones": f["stones"]}
        with open(json_dir / f"{Path(f['key']).stem}.json", "w") as out:
            json.dump(data, out, indent=2)


def run_game(s3, game, upload=False, max_images=None):
    """Build (and optionally upload) the game JSON for one game from games.get_games_at."""
    manifest = build_manifest(s3, game)
    game_id = manifest["gameId"]
    total = sum(len(keys) for keys in manifest["images"].values())
    print(f"\n=== {game_id}: {game['team1']} vs {game['team2']} ({total} images) ===")

    frames = frames_for_game(s3, manifest, max_images)

    raw_dir = REPO_ROOT / "raw_curling_data" / game_id
    parsed_dir = REPO_ROOT / "parsed_curling_data" / game_id
    write_frames(frames, game_id, raw_dir)

    parse.parse_curling_frames(
        input_dir=str(raw_dir),
        output_dir=str(parsed_dir),
        sheet_num=SHEET_NUMBER[manifest["sheet"]],
        yolo_tolerance=STONE_TOLERANCE_PX,
        game_id=game_id,
        save_individual_frames=False,
        send_to_api=upload,
    )

    result = parsed_dir / "json" / f"{game_id}.json"
    if not result.exists():
        print(f"No game JSON was written for {game_id} (no frames?).")
        return None
    return result


def main():
    parser = argparse.ArgumentParser(description="Build the game JSON for the games in progress at a time.")
    parser.add_argument("time", help="query time, e.g. 2026-10-26T18:00 (no offset = Denver time)")
    parser.add_argument("--sheet", choices=sorted(SHEET_NUMBER), help="only this sheet")
    parser.add_argument("--max-images", type=int, help="only the first N images per camera (quick test)")
    parser.add_argument("--upload", action="store_true", help="PUT each game JSON to the storage API")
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
            run_game(s3, game, upload=args.upload, max_images=args.max_images)
        except Exception:
            failed += 1
            print(f"Game on sheet {game['sheet']} failed:", file=sys.stderr)
            traceback.print_exc()  # keep going so one bad game doesn't stop the rest

    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
