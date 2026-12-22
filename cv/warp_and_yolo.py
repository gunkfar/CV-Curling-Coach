from pathlib import Path
import sys
import cv2

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "pipeline"))

import camera_calibration_v2 as cc
import color_detection as color

CROPS_DIR = HERE / "vod_test_crops"
WARPED_DIR = HERE / "vod_warped_50"
YOLO_DIR = HERE / "vod_yolo_warped_outputs"

# Matches what your earlier note mapped: cam_top -> camera8, cam_bot -> camera2
CAM_MAP = {
    "top": 8,
    "bot": 2,
}
VIEW = "wide"


def fit_to_calibration_canvas(img, target_w=1280, target_h=1024):
    """Stretch rotated VOD crop to 1280x1024 to match the anamorphic v2 calibration frame."""
    return cv2.resize(img, (target_w, target_h), interpolation=cv2.INTER_CUBIC)


def main():
    WARPED_DIR.mkdir(parents=True, exist_ok=True)
    YOLO_DIR.mkdir(parents=True, exist_ok=True)

    imgs = sorted(CROPS_DIR.glob("*.jpg"))
    if not imgs:
        raise FileNotFoundError(f"No .jpg files found in {CROPS_DIR}")

    print(f"Processing {len(imgs)} images...")
    for p in imgs:
        name = p.stem.lower()
        if "cam_top" in name:
            cam_id = CAM_MAP["top"]
        elif "cam_bot" in name:
            cam_id = CAM_MAP["bot"]
        else:
            print(f"Skipping (unknown camera): {p.name}")
            continue

        img = cv2.imread(str(p))
        if img is None:
            print(f"Skipping (unreadable): {p.name}")
            continue

        # Ensure horizontal camera orientation before calibration warp
        h, w = img.shape[:2]
        if h > w:
            img = cv2.rotate(img, cv2.ROTATE_90_CLOCKWISE)

        # v2 render_topdown expects full-frame 1280x1024 (anamorphic, no letterbox bars)
        calib_input = fit_to_calibration_canvas(img, 1280, 1024)
        warped = cc.render_topdown(calib_input, camera_id=cam_id, view=VIEW)

        warped_path = WARPED_DIR / f"{p.stem}_topdown.png"
        cv2.imwrite(str(warped_path), warped)

        detections = color.detect_stones(warped) or []
        vis = warped.copy()
        for d in detections:
            box = d.get("box")
            if box and len(box) == 4:
                x1, y1, x2, y2 = (round(v) for v in box)
                box_color = (0, 200, 0) if d.get("color") == "green" else (0, 220, 255)
                cv2.rectangle(vis, (x1, y1), (x2, y2), box_color, 2)

        cv2.imwrite(str(YOLO_DIR / f"{p.stem}_yolo.png"), vis)
        print(f"{p.name} (cam {cam_id}): {len(detections)} stones")

    print(f"Warped images -> {WARPED_DIR}")
    print(f"YOLO outputs  -> {YOLO_DIR}")


if __name__ == "__main__":
    main()