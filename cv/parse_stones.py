import json
import math
import os
import urllib.error
import urllib.request
from pathlib import Path

SHEET_CAMERA_MAP = {
    1: (1, 7),
    2: (2, 8),
    3: (3, 9),
    4: (4, 10),
    5: (5, 11),
    6: (6, 12),
}

STORAGE_API_BASE_URL = "https://rockcreekcurling.com/api/coach/storage"


def _load_dotenv_if_present(dotenv_path=".env"):
    env_file = Path(dotenv_path)
    if not env_file.exists():
        return

    with open(env_file, "r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[len("export "):].strip()
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            if key and key not in os.environ:
                os.environ[key] = value


def send_game_json_to_api(game_id, payload, dotenv_path=".env"):
    _load_dotenv_if_present(dotenv_path)
    api_key = os.environ.get("COACH_API_KEY", "").strip()
    if not api_key:
        print("[API WARNING] COACH_API_KEY is not set in environment or .env; skipping API upload.")
        return None

    url = f"{STORAGE_API_BASE_URL}/{game_id}"
    body_bytes = json.dumps(payload).encode("utf-8")

    request = urllib.request.Request(
        url=url,
        data=body_bytes,
        method="PUT",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        },
    )

    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            status_code = response.getcode()
            response_text = response.read().decode("utf-8", errors="replace")
            print(f"[API SUCCESS] Uploaded game '{game_id}' (HTTP {status_code}).")
            try:
                return json.loads(response_text)
            except json.JSONDecodeError:
                return response_text
    except urllib.error.HTTPError as e:
        error_body = e.read().decode("utf-8", errors="replace")
        print(f"[API ERROR] HTTP {e.code} uploading game '{game_id}': {error_body}")
        return None
    except urllib.error.URLError as e:
        print(f"[API ERROR] Network error uploading game '{game_id}': {e.reason}")
        return None


def post_parse_lookback_and_fix(parsed_frames, double_gap_threshold=100.0):
    if not parsed_frames:
        return parsed_frames

    fixed_frames = []
    ends_dict = {}
    for pf in parsed_frames:
        end_num = pf.get("end_num", 0)
        if end_num not in ends_dict:
            ends_dict[end_num] = []
        ends_dict[end_num].append(pf)

    sorted_end_nums = sorted(ends_dict.keys())
    expected_ends = list(range(min(sorted_end_nums), min(sorted_end_nums) + len(sorted_end_nums))) if sorted_end_nums else []
    if sorted_end_nums != expected_ends:
        print(f"[GAME STATE WARNING] End sequence has gaps or is non-contiguous: detected ends are {sorted_end_nums}.")

    for end_num, frames_in_end in ends_dict.items():
        frames_in_end.sort(key=lambda x: x["time"])
        
        if len(frames_in_end) >= 17:
            fixed_frames.extend(frames_in_end)        
            if len(frames_in_end) != 17:
                print(f"[GAME STATE WARNING] End {end_num} has {len(frames_in_end)} frames. Each curling end should have exactly 17 frames.")
            continue

        rebuilt_end_frames = []
        
        for i in range(len(frames_in_end)):
            current_frame = frames_in_end[i]
            
            if i > 0:
                prev_frame = rebuilt_end_frames[-1]
                time_delta = current_frame["time"] - prev_frame["time"]
                
                # --- HELPER: Get added color between frames ---
                def get_added_color(frame_a, frame_b):
                    count_a = {"green": sum(1 for s in frame_a["stones"] if s["color"] == "green"),
                               "yellow": sum(1 for s in frame_a["stones"] if s["color"] == "yellow")}
                    count_b = {"green": sum(1 for s in frame_b["stones"] if s["color"] == "green"),
                               "yellow": sum(1 for s in frame_b["stones"] if s["color"] == "yellow")}
                    if count_b["green"] > count_a["green"]:
                        return "green"
                    elif count_b["yellow"] > count_a["yellow"]:
                        return "yellow"
                    return None

                color_violation = False
                if len(rebuilt_end_frames) >= 2:
                    col_prev_prev = get_added_color(rebuilt_end_frames[-2], rebuilt_end_frames[-1])
                    col_prev_curr = get_added_color(rebuilt_end_frames[-1], current_frame)
                    if col_prev_prev is not None and col_prev_curr is not None and col_prev_prev == col_prev_curr:
                        color_violation = True

                # --- HIERARCHICAL LOGIC WITH 16-FRAME GUARD ---
                # Double-hog only allowed if len(frames_in_end) <= 15 (meaning at least 2 frames are missing overall)
                if time_delta >= double_gap_threshold and len(frames_in_end) <= 15:
                    print(f"[LOOKBACK WARNING] End {end_num}: Large time gap of {time_delta:.1f}s detected "
                          f"between timestamp {prev_frame['time']:.1f}s and {current_frame['time']:.1f}s.")
                    print(f"[LOOKBACK FIX] Injecting 2 synthetic missing frames (Double Hogged Stones).")
                    
                    t1 = prev_frame["time"] + (time_delta / 3.0)
                    t2 = prev_frame["time"] + (2.0 * time_delta / 3.0)
                    for t_synth in [t1, t2]:
                        synth_frame = prev_frame.copy()
                        synth_frame["time"] = t_synth
                        synth_frame["shot_num"] = len(rebuilt_end_frames)
                        synth_frame["source_filename"] = f"{prev_frame.get('source_filename', 'frame')}_synth_{len(rebuilt_end_frames) + 1}"
                        rebuilt_end_frames.append(synth_frame)
                
                elif color_violation:
                    # Primary Single-Hog Check (Color alternation break)
                    print(f"[LOOKBACK WARNING] End {end_num}: Single hog detected via Color Alternation Break "
                          f"between timestamp {prev_frame['time']:.1f}s and {current_frame['time']:.1f}s.")
                    print(f"[LOOKBACK FIX] Injecting 1 synthetic missing frame.")
                    
                    t_synth = prev_frame["time"] + (time_delta / 2.0)
                    synth_frame = prev_frame.copy()
                    synth_frame["time"] = t_synth
                    synth_frame["shot_num"] = len(rebuilt_end_frames)
                    synth_frame["source_filename"] = f"{prev_frame.get('source_filename', 'frame')}_synth_{len(rebuilt_end_frames) + 1}"
                    rebuilt_end_frames.append(synth_frame)

            current_frame["shot_num"] = len(rebuilt_end_frames)
            rebuilt_end_frames.append(current_frame)

        # --- TRAILING PASS: Catch last-stone(s) hogged where no subsequent frame exists ---
        while len(rebuilt_end_frames) < 17:
            last_frame = rebuilt_end_frames[-1]
            synth_time = last_frame["time"] + 40.0
            synth_frame = last_frame.copy()
            synth_frame["time"] = synth_time
            synth_frame["shot_num"] = len(rebuilt_end_frames)
            synth_frame["source_filename"] = f"{last_frame.get('source_filename', 'frame')}_synth_trailing_{len(rebuilt_end_frames) + 1}"
            print(f"[LOOKBACK FIX] End {end_num}: Injecting trailing synthetic frame at {synth_time:.1f}s (Last Stone Hogged case).")
            rebuilt_end_frames.append(synth_frame)

        if len(rebuilt_end_frames) != 17:
            print(f"[GAME STATE WARNING] End {end_num} resulted in {len(rebuilt_end_frames)} frames after lookback. Each curling end should have exactly 17 frames.")

        fixed_frames.extend(rebuilt_end_frames)
        
    return fixed_frames

def parse_curling_frames(input_dir="raw_data", output_dir="parsed_data", sheet_num=1, yolo_tolerance=2.5, game_id="game_sheet1", save_individual_frames=False, send_to_api=False, position_origin_px=None):
    """Parse frames; optionally rotate positions relative to a pixel origin for the website's house-up view."""

    # Setup input and output directories for JSON
    json_in = Path(input_dir) / "json" #input folder must contain just the frames of the two cameras for that specific sheet for that game, any json combining must come post parsing
    json_out = Path(output_dir) / "json"
    json_out.mkdir(parents=True, exist_ok=True) 


    print(f"Parsing frames and detecting ends from '{input_dir}'...")

    # Load all sorted frame JSON files from the input directory
    json_files = sorted(json_in.glob("*.json"), key=lambda p: p.name)
    resolved_game_id = game_id
    if json_files:
        try:
            with open(json_files[0], "r") as first_f:
                first_entry_data = json.load(first_f)
            if isinstance(first_entry_data, dict) and first_entry_data.get("gameID"):
                resolved_game_id = str(first_entry_data["gameID"])
        except Exception as e:
            print(f"[API WARNING] Could not read gameID from '{json_files[0].name}': {e}. Falling back to '{game_id}'.")


    frames = []
    for jf in json_files:
        with open(jf, "r") as f:
            data = json.load(f)
            data["source_filename"] = jf.stem  # Store the original filename stem
            frames.append(data)

    # Guard clause if no frames are found
    if not frames:
        print("No frames found to parse.")
        return

    frames.sort(key=lambda x: x["time"])

    parsed_frames = []
    current_end = 0 #can use this var to add end num to jsons
    current_shot_number = 0 #DONT use this var to add shot num to jsons, backwards edge case code later gives (hopefully) correct final num shot
    max_stones_in_current_end = 0

    cam_house_1, cam_house_2 = SHEET_CAMERA_MAP.get(sheet_num, (1, 7)) #get cameras for given sheet (1 as default)

    # Helper function to check if two frames represent the exact same resting state (look backward)
    def is_same_resting_state(stones_a, stones_b, tol):
        if len(stones_a) != len(stones_b):
            return False
        
        b_remaining = list(stones_b)
        
        # For each stone in A, find its closest matching stone of the same color in B (using greedy appraoch to find closest rock instead of sorting by position due to YOLO jitter)
        for sa in stones_a:
            best_idx = -1
            min_dist = float('inf')
            
            for i, sb in enumerate(b_remaining):
                if sa["color"] == sb["color"]:
                    dist = math.hypot(sa["position"][0] - sb["position"][0], 
                                    sa["position"][1] - sb["position"][1])
                    if dist < min_dist:
                        min_dist = dist
                        best_idx = i
                        
            # If no same-color stone is within tolerance, states don't match
            if best_idx == -1 or min_dist > tol:
                return False
                
            # Remove the matched stone so it can't be double-claimed
            b_remaining.pop(best_idx)
            
        return True

    # Helper function to determine if a frame is unsettled (look foward to see if stones are moving)
    def is_unsettled_frame(curr_stones, next_stones, tol):
        if not next_stones:
            return False
            
        next_remaining = list(next_stones)
        
        # For each stone in current, find its closest matching stone of the same color in next (using greedy as described above)
        for cs in curr_stones:
            best_idx = -1
            min_dist = float('inf')
            
            for i, ns in enumerate(next_remaining):
                if cs["color"] == ns["color"]:
                    dist = math.hypot(cs["position"][0] - ns["position"][0], 
                                    cs["position"][1] - ns["position"][1])
                    if dist < min_dist:
                        min_dist = dist
                        best_idx = i
                        
            # If any stone moved further than tolerance, the frame is unsettled
            if best_idx == -1 or min_dist > tol:
                return True
                
            # Remove the matched stone so it can't be double-claimed
            next_remaining.pop(best_idx)
            
        return False

    pending_start_frame = None
    committed_start_ends = set()

    # Main iteration through all raw frames
    for i in range(len(frames)):
        current = frames[i]
        cam_in_frame = current.get("camera")
        
        # Determine house being shot from and house being shot at based on alternating ends
        if current_end % 2 == 0:
            house_shot_from = cam_house_1
            house_shot_at = cam_house_2
        else:
            house_shot_from = cam_house_2
            house_shot_at = cam_house_1
        active_camera = house_shot_at

        # Discard frames that do not match the target house camera being shot at
        if cam_in_frame != active_camera:
            continue

        stones = current["stones"]
        num_stones = len(stones)
        
        # Handle frames where no stones are detected on the sheet
        if num_stones == 0:
            # Look ahead across the next 2 frames to verify sustained empty board state
            upcoming_zeros = sum(
                1 for k in range(i, min(i + 2, len(frames)))
                  if frames[k].get("camera") in (cam_house_1, cam_house_2) and len(frames[k]["stones"]) == 0)
            
            if max_stones_in_current_end >= 4 and upcoming_zeros >= 2:
                current_end += 1
                current_shot_number = 0
                max_stones_in_current_end = 0
                # Recalculate active camera for the new end immediately
                if current_end % 2 == 0:
                    house_shot_from = cam_house_1
                    house_shot_at = cam_house_2
                else:
                    house_shot_from = cam_house_2
                    house_shot_at = cam_house_1
                active_camera = house_shot_at

            # Keep track of the latest empty frame at the active camera as candidate start frame
            pending_start_frame = current
            continue

        # Check if we need to commit the starting empty frame for the current end before processing stones
        if current_end not in committed_start_ends:
            if pending_start_frame is not None:
                start_frame = pending_start_frame.copy()
            else:
                start_frame = current.copy()
            start_frame["end_num"] = current_end
            if not (parsed_frames and parsed_frames[-1].get("source_filename") == start_frame.get("source_filename")):
                parsed_frames.append(start_frame)
            committed_start_ends.add(current_end)

        # Check if the game is in the teardown/clearing phase (stone count dropping from at least 4 to 0) 
        if max_stones_in_current_end >= 4 and num_stones < max_stones_in_current_end: # might want to change to lower/higher number but 4 seems like a good spot based on youtube feeds
            future_stones = [
                len(frames[k]["stones"]) for k in range(i, len(frames)) 
                if frames[k].get("camera") == active_camera
            ]
            if 0 in future_stones:
                zero_idx = future_stones.index(0)
                clearing_segment = future_stones[:zero_idx + 1]
                # Filter out clearing phase frames if stone counts strictly decrease down to 0, should work as iamges are usually cleared in 1-2 frames
                if len(clearing_segment) > 1 and all(clearing_segment[j] >= clearing_segment[j+1] for j in range(len(clearing_segment) - 1)):
                    continue

        # Track the maximum number of stones observed in the current end
        if num_stones > max_stones_in_current_end:
            max_stones_in_current_end = num_stones

        # Get stones from the immediate next frame for motion check
        next_frame_stones = []
        for k in range(i + 1, len(frames)):
            if frames[k].get("camera") == active_camera:
                next_frame_stones = frames[k]["stones"]
                break
        
        # Skip frames where stones are actively moving (unsettled)
        if is_unsettled_frame(stones, next_frame_stones, yolo_tolerance):
            continue

        # Skip duplicate static frames that match the previous resting state
        if parsed_frames:
            same_end_parsed = [pf for pf in parsed_frames if pf.get("end_num") == current_end and len(pf["stones"]) > 0]
            if same_end_parsed:
                last_accepted_stones = same_end_parsed[-1]["stones"]
                if is_same_resting_state(stones, last_accepted_stones, yolo_tolerance):
                    continue

        # Calc number of shots in this end
        shots_in_this_end = [pf for pf in parsed_frames if pf.get("end_num") == current_end and len(pf["stones"]) > 0]
        current_shot_number = len(shots_in_this_end)

        # Append the successfully filtered stable frame, may have to change this for CV pipeline
        current["end_num"] = current_end
        current["shot_num"] = current_shot_number # not actual confirmed current shot, still have to account for edge cases
        parsed_frames.append(current)
        
    # Ensure any pending start frame for the final active end is committed if not already
    if pending_start_frame is not None and current_end not in committed_start_ends:
        start_frame = pending_start_frame.copy()
        start_frame["end_num"] = current_end
        if not (parsed_frames and parsed_frames[-1].get("source_filename") == start_frame.get("source_filename")):
            parsed_frames.append(start_frame)
        committed_start_ends.add(current_end)

    parsed_frames = post_parse_lookback_and_fix(parsed_frames) #fix edge cases, now should have accurate shots and end nums
    print(f"\nFiltering complete. Retained {len(parsed_frames)} stable frames")

    # --- CONSOLIDATED GAME STATE WARNING ---
    ends_dict = {}
    for pf in parsed_frames:
        end_num = pf.get("end_num", 0)
        if end_num not in ends_dict:
            ends_dict[end_num] = []
        ends_dict[end_num].append(pf)

    total_detected_ends = len(ends_dict)
    total_game_frames = len(parsed_frames)
    expected_total_frames = 8 * 17

    if total_detected_ends != 8 or total_game_frames != expected_total_frames:
        print(f"[GAME STATE WARNING] Structure mismatch: Detected {total_detected_ends} ends "
              f"with {total_game_frames} total frames. Expected 8 ends ({expected_total_frames} frames). "
              f"This discrepancy may be due to an extra end resulting from a tie or missing frame data.")
    
# --- BUILD SINGLE COLLAPSED GAME JSON ---
    game_data = {
        "gameID": resolved_game_id,
        "frames": []
    }

    for pf in parsed_frames:
        filename = pf.get("source_filename")
        src_json = json_in / f"{filename}.json" if filename else None

        if src_json and src_json.exists():
            with open(src_json, "r") as jf_in:
                j_data = json.load(jf_in)
            j_data["end_num"] = pf.get("end_num")
            j_data["shot_num"] = pf.get("shot_num")
        else:
            j_data = pf

        if j_data.get("shot_num") == 0: #remove first empty frame for UI team
            continue

        # Parsing uses raw pixels; only the final output coordinates are converted here.
        rotated_stones = []
        for stone in j_data.get("stones", []):
            rotated_stone = stone.copy()
            pos = stone.get("position")
            if pos is not None and len(pos) >= 2:
                old_x, old_y = pos[0], pos[1]
                if position_origin_px is None:
                    rotated_stone["position"] = [-old_y, old_x]
                else:
                    rotated_stone["position"] = [
                        old_y - position_origin_px[1],
                        position_origin_px[0] - old_x,
                    ]
            rotated_stones.append(rotated_stone)



        # Construct clean frame object (stripping source_filename, keeping time and camera)
        clean_frame = {
            "end_num": j_data.get("end_num"),
            "shot_num": j_data.get("shot_num"),
            "time": j_data.get("time"),
            "camera": j_data.get("camera"),
            "stones": rotated_stones
        }
        game_data["frames"].append(clean_frame)

        # Optional: Save individual frames if requested for testing
        if save_individual_frames and filename:
            dst_json = json_out / f"{filename}.json"
            with open(dst_json, "w") as jf_out:
                json.dump(j_data, jf_out, indent=2)

    # Save the single collapsed game JSON file
    game_output_path = json_out / f"{game_id}.json"
    with open(game_output_path, "w") as f_out:
        json.dump(game_data, f_out, indent=2)

    print(f"Collapsed game JSON successfully saved to '{game_output_path}'.")

    if send_to_api:
        send_game_json_to_api(resolved_game_id, game_data)

    return parsed_frames
