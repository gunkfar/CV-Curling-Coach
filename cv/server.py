"""
server.py

Small Flask service so the website can run the CV pipeline for one game.

Run from the repo root (parse_stones reads COACH_API_KEY from ./.env):
    python cv/server.py

Endpoints:
    GET  /health                    -> {"status": "ok"}
    POST /games/<gameId>/run        -> starts the pipeline in the background (202)
         ?upload=true                  upload the result to the storage API (what the website reads)
         ?max_images=5                 quick test: first N images per camera
         ?wait=true                    wait and return the game JSON instead (for testing)
    GET  /games/<gameId>/status     -> idle / running / done / failed
"""

import json
import threading
import traceback
from datetime import datetime

from flask import Flask, jsonify, request

import script  # the CV pipeline (cv/script.py)

app = Flask(__name__)

s3 = script.make_s3_client()       # created once, reused for every game
pipeline_lock = threading.Lock()   # one game at a time: the YOLO model is shared
status = {}                        # gameId -> {"state": ..., "error": ...}
status_lock = threading.Lock()


def find_game(game_id):
    """
    Look up the game for a gameId like '2026-10-26-1830-A' using the draw API.
    Returns the game dict that script.run_game expects, or None if no game
    started at that time on that sheet. Raises ValueError for a bad format.
    """
    date_part, time_part, sheet = game_id.rsplit("-", 2)
    start = datetime.strptime(
        f"{date_part} {time_part}", "%Y-%m-%d %H%M"
    ).replace(tzinfo=script.DENVER)

    for game in script.get_games_at(start):
        if game["sheet"] == sheet and game["start"] == start:
            return game
    return None


def process_game(game, game_id, upload, max_images):
    """Run the whole pipeline for one game and record how it went."""
    try:
        with pipeline_lock:
            result_path = script.run_game(s3, game, upload=upload, max_images=max_images)
        if result_path is None:
            raise RuntimeError("no frames found")
        with status_lock:
            status[game_id] = {"state": "done", "error": None}
        return result_path
    except Exception as e:
        traceback.print_exc()
        with status_lock:
            status[game_id] = {"state": "failed", "error": str(e)}
        return None


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/games/<game_id>/status")
def game_status(game_id):
    with status_lock:
        return jsonify(status.get(game_id, {"state": "idle", "error": None}))

# Starts process_game in a separate thread and immediately answers 202 accepted 
@app.post("/games/<game_id>/run")
def run_pipeline_for_game(game_id):
    upload = request.args.get("upload", "false").lower() == "true"
    max_images = request.args.get("max_images", type=int)
    wait = request.args.get("wait", "false").lower() == "true"

    try:
        game = find_game(game_id)
    except ValueError:
        return jsonify({"error": f"Badly formatted gameId '{game_id}'"}), 400
    if game is None:
        return jsonify({"error": f"No game started at the time in '{game_id}'"}), 404

    # The website asks again while it waits, so "already running" is a normal answer
    with status_lock:
        if status.get(game_id, {}).get("state") == "running":
            return jsonify({"state": "running", "error": None}), 202
        status[game_id] = {"state": "running", "error": None}

    if wait:
        result_path = process_game(game, game_id, upload, max_images)
        if result_path is None:
            with status_lock:
                return jsonify(status[game_id]), 500
        with open(result_path) as f:
            return jsonify(json.load(f))

    threading.Thread(
        target=process_game,
        args=(game, game_id, upload, max_images),
        daemon=True,  # stops with the server on Ctrl+C
    ).start()
    return jsonify({"state": "running", "error": None}), 202


if __name__ == "__main__":
    # 0.0.0.0 so the website's Docker container can reach it.
    # No debug mode: its auto-reloader would load everything (and YOLO) twice.
    app.run(host="0.0.0.0", port=5000)