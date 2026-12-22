"""
Standalone test script to prepare VOD crops from cv/vod_test_crops/ and run them
through camera_calibration_v2.render_topdown WITHOUT modifying any existing files.

Run from the repo root:
    python cv/vod_render_test.py                     # process first frame per camera
    python cv/vod_render_test.py --limit 5           # first 5 frames per camera
    python cv/vod_render_test.py --all               # all frames
    python cv/vod_render_test.py --view house        # house view instead of wide
    python cv/vod_render_test.py --scale letterbox   # pad to 1280x1024 instead of stretch

Outputs go to cv/vod_test_outputs/ (originals in cv/vod_test_crops/ are untouched).

Note:
    Sheet B in cv_1080p.png uses camera8 (top crop, no logos) and camera2 (bot crop,
    World Curling / #CURLCLEAN logos). Both crops are rotated 90 degrees clockwise to
    match the raw calibration orientations in camera8.json and camera2.json.

    Because the VOD crops are ~2.1:1 after rotation (506x241 / 495x240) and already
    appear partially de-squeezed/undistorted compared to raw 1280x1024 S3 frames
    (pixel_aspect=1.422), passing them through the existing v2 calibrations is for
    testing/comparison only — accurate geometry will require VOD-specific calibration.
"""

import argparse
import sys
from pathlib import Path

import cv2
import numpy as np

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import camera_calibration_v2 as cc

DEFAULT_IN_DIR = HERE / "vod_test_crops"
DEFAULT_OUT_DIR = HERE / "vod_test_outputs"

# Sheet B mapping confirmed against cv_1080p.png and camera2/camera8 calibrations
CROP_TO_CAMERA = {
    "top": 8,  # no World Curling / #CURLCLEAN logos; back line at top -> right after 90 CW
    "bot": 2,  # World Curling / #CURLCLEAN logos; back line at bottom -> left after 90 CW
}

CALIB_W, CALIB_H = 1280, 1024


def prepare_for_v2_render(img, rotate=cv2.ROTATE_90_CLOCKWISE, scale_mode="stretch"):
    """Rotate a portrait VOD crop to landscape and fit it to 1280x1024."""
    rotated = cv2.rotate(img, rotate) if rotate is not None else img.copy()

    if scale_mode == "stretch":
        prepared = cv2.resize(rotated, (CALIB_W, CALIB_H), interpolation=cv2.INTER_CUBIC)
    elif scale_mode == "letterbox":
        h, w = rotated.shape[:2]
        scale = min(CALIB_W / w, CALIB_H / h)
        new_w, new_h = int(round(w * scale)), int(round(h * scale))
        resized = cv2.resize(rotated, (new_w, new_h), interpolation=cv2.INTER_CUBIC)
        prepared = np.zeros((CALIB_H, CALIB_W, 3), dtype=rotated.dtype)
        off_x = (CALIB_W - new_w) // 2
        off_y = (CALIB_H - new_h) // 2
        prepared[off_y : off_y + new_h, off_x : off_x + new_w] = resized
    else:
        raise ValueError(f"Unknown scale_mode: {scale_mode!r}")

    return rotated, prepared


def make_comparison(rotated, topdown, label_left, label_right):
    """Place the rotated VOD crop above the render_topdown output for quick inspection."""
    target_w = max(rotated.shape[1], topdown.shape[1])

    def fit_width(im, text):
        scale = target_w / im.shape[1]
        resized = cv2.resize(
            im,
            (target_w, max(1, int(round(im.shape[0] * scale)))),
            interpolation=cv2.INTER_AREA if scale < 1 else cv2.INTER_CUBIC,
        )
        cv2.rectangle(resized, (0, 0), (target_w, 34), (0, 0, 0), -1)
        cv2.putText(
            resized, text, (10, 24), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 255, 255), 2
        )
        return resized

    return np.vstack([fit_width(rotated, label_left), fit_width(topdown, label_right)])


def main():
    parser = argparse.ArgumentParser(
        description="Test running cv/vod_test_crops through camera_calibration_v2.render_topdown."
    )
    parser.add_argument("--in-dir", type=Path, default=DEFAULT_IN_DIR)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument("--view", choices=sorted(cc.VIEWS), default="wide")
    parser.add_argument("--scale", choices=("stretch", "letterbox"), default="stretch")
    parser.add_argument("--top-cam", type=int, default=CROP_TO_CAMERA["top"])
    parser.add_argument("--bot-cam", type=int, default=CROP_TO_CAMERA["bot"])
    parser.add_argument("--limit", type=int, default=1, help="Max images per camera")
    parser.add_argument("--all", action="store_true", help="Process all images")
    args = parser.parse_args()

    cam_map = {"top": args.top_cam, "bot": args.bot_cam}
    args.out_dir.mkdir(parents=True, exist_ok=True)

    for tag in ("top", "bot"):
        cam_id = cam_map[tag]
        files = sorted(args.in_dir.glob(f"cam_{tag}_*.jpg"))
        if not args.all:
            files = files[: args.limit]
        if not files:
            print(f"[SKIP] No cam_{tag}_*.jpg files in {args.in_dir}")
            continue

        print(f"\nProcessing {len(files)} '{tag}' crop(s) as camera{cam_id} ({args.view}, {args.scale})")
        for path in files:
            img = cv2.imread(str(path))
            if img is None:
                print(f"  [WARN] Could not read {path.name}")
                continue

            rotated, prepared = prepare_for_v2_render(img, scale_mode=args.scale)
            topdown = cc.render_topdown(prepared, camera_id=cam_id, view=args.view)

            stem = path.stem
            out_prep = args.out_dir / f"{stem}_prepared_{args.scale}.png"
            out_td = args.out_dir / f"{stem}_cam{cam_id}_{args.view}_{args.scale}.png"
            out_cmp = args.out_dir / f"{stem}_compare_{args.scale}.png"

            cv2.imwrite(str(out_prep), prepared)
            cv2.imwrite(str(out_td), topdown)
            cmp_img = make_comparison(
                rotated,
                topdown,
                f"{path.name} rotated 90 CW ({rotated.shape[1]}x{rotated.shape[0]})",
                f"camera{cam_id} render_topdown ({args.view}, {args.scale})",
            )
            cv2.imwrite(str(out_cmp), cmp_img)
            print(f"  -> {out_cmp.name}")

    print(f"\nDone. Outputs written to {args.out_dir.resolve()}")


if __name__ == "__main__":
    main()
