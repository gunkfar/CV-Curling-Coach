from pathlib import Path
import cv2

VIDEO_PATH = "test_clip.mp4"
OUT_DIR = Path("vod_test_crops")
TARGET_FRAMES = 25          # 25 frames x 2 cameras = 50 cropped images
RESIZE_TO_CALIB = False     # Keep False for ~0.48 aspect ratio crops

TOP_BOX = (842, 40, 241, 506)
BOT_BOX = (840, 552, 240, 495)

OUT_DIR.mkdir(parents=True, exist_ok=True)
cap = cv2.VideoCapture(VIDEO_PATH)
if not cap.isOpened():
    raise RuntimeError(f"Could not open {VIDEO_PATH}")

total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
fps = cap.get(cv2.CAP_PROP_FPS) or 60.0
step = max(1, total_frames // TARGET_FRAMES)

saved = 0
for idx in range(0, total_frames, step):
    if saved >= TARGET_FRAMES * 2:
        break
    cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
    ok, frame = cap.read()
    if not ok:
        break

    h_img, w_img = frame.shape[:2]
    ts_sec = int(idx / fps)

    for cam_id, (x, y, w, h) in (("top", TOP_BOX), ("bot", BOT_BOX)):
        x0, y0 = max(0, x), max(0, y)
        x1, y1 = min(w_img, x + w), min(h_img, y + h)
        crop = frame[y0:y1, x0:x1]
        if RESIZE_TO_CALIB:
            crop = cv2.resize(crop, (1280, 1024), interpolation=cv2.INTER_AREA)
        out_name = OUT_DIR / f"cam_{cam_id}_t{ts_sec:04d}s_f{idx:06d}.jpg"
        cv2.imwrite(str(out_name), crop)
        saved += 1

cap.release()
print(f"Saved {saved} cropped images to {OUT_DIR.resolve()}")