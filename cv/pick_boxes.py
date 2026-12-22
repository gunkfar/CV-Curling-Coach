import cv2

img = cv2.imread("cv_1080p.png")
if img is None:
    raise FileNotFoundError("Could not find cv_1080p.png in the current folder.")

H, W = img.shape[:2]

def pick_box(label):
    state = {
        "zoom": 1.0,
        "ox": 0.0,
        "oy": 0.0,
        "dragging_box": False,
        "panning": False,
        "pan_start": (0, 0),
        "p0": None,
        "p1": None,
        "done": False,
    }
    win = f"{label} — wheel:zoom, rdrag:pan, ldrag:box, ENTER:save, C:clear"

    def to_img(sx, sy):
        return (state["ox"] + sx / state["zoom"], state["oy"] + sy / state["zoom"])

    def on_mouse(event, x, y, flags, _):
        if event == cv2.EVENT_MOUSEWHEEL:
            ix, iy = to_img(x, y)
            factor = 1.25 if flags > 0 else 0.8
            state["zoom"] = max(1.0, min(12.0, state["zoom"] * factor))
            state["ox"] = ix - x / state["zoom"]
            state["oy"] = iy - y / state["zoom"]
        elif event == cv2.EVENT_RBUTTONDOWN:
            state["panning"] = True
            state["pan_start"] = (x, y)
        elif event == cv2.EVENT_RBUTTONUP:
            state["panning"] = False
        elif event == cv2.EVENT_MOUSEMOVE and state["panning"]:
            dx = (x - state["pan_start"][0]) / state["zoom"]
            dy = (y - state["pan_start"][1]) / state["zoom"]
            state["ox"] -= dx
            state["oy"] -= dy
            state["pan_start"] = (x, y)
        elif event == cv2.EVENT_LBUTTONDOWN:
            state["dragging_box"] = True
            state["p0"] = to_img(x, y)
            state["p1"] = state["p0"]
        elif event == cv2.EVENT_MOUSEMOVE and state["dragging_box"]:
            state["p1"] = to_img(x, y)
        elif event == cv2.EVENT_LBUTTONUP and state["dragging_box"]:
            state["dragging_box"] = False
            state["p1"] = to_img(x, y)

    cv2.namedWindow(win, cv2.WINDOW_NORMAL)
    cv2.resizeWindow(win, 1280, 800)
    cv2.setMouseCallback(win, on_mouse)

    while True:
        view_w, view_h = 1280, 800
        # Build zoomed canvas by sampling image coordinates directly
        xs = state["ox"] + (cv2.repeat(
            (cv2.range(view_w) if hasattr(cv2, "range") else None), 1, 1
        ) if False else 0)

        # Fast numpy-backed viewport crop + nearest/linear zoom for crisp pixel edges
        import numpy as np
        gx = state["ox"] + np.arange(view_w, dtype=np.float32) / state["zoom"]
        gy = state["oy"] + np.arange(view_h, dtype=np.float32) / state["zoom"]
        map_x, map_y = np.meshgrid(gx, gy)
        interp = cv2.INTER_NEAREST if state["zoom"] >= 3.0 else cv2.INTER_LINEAR
        canvas = cv2.remap(img, map_x, map_y, interpolation=interp, borderMode=cv2.BORDER_CONSTANT, borderValue=(20, 20, 20))

        # Cursor crosshair + exact image pixel readout
        mx, my = to_img(view_w // 2, view_h // 2)
        if state["p0"] and state["p1"]:
            x0, y0 = state["p0"]
            x1, y1 = state["p1"]
            rx0, rx1 = int(round(min(x0, x1))), int(round(max(x0, x1)))
            ry0, ry1 = int(round(min(y0, y1))), int(round(max(y0, y1)))
            sx0 = int(round((rx0 - state["ox"]) * state["zoom"]))
            sy0 = int(round((ry0 - state["oy"]) * state["zoom"]))
            sx1 = int(round((rx1 - state["ox"]) * state["zoom"]))
            sy1 = int(round((ry1 - state["oy"]) * state["zoom"]))
            cv2.rectangle(canvas, (sx0, sy0), (sx1, sy1), (0, 255, 0), 2)
            info = f"zoom={state['zoom']:.1f}x  box=({rx0}, {ry0}, {rx1-rx0}, {ry1-ry0})  [{rx0}..{rx1}, {ry0}..{ry1}]"
        else:
            info = f"zoom={state['zoom']:.1f}x  center=({int(mx)}, {int(my)})"

        cv2.rectangle(canvas, (0, 0), (view_w, 34), (0, 0, 0), -1)
        cv2.putText(canvas, info, (12, 23), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 255, 255), 2)
        cv2.imshow(win, canvas)

        key = cv2.waitKey(20) & 0xFF
        if key in (13, 10) and state["p0"] and state["p1"]:  # ENTER
            x0, y0 = state["p0"]
            x1, y1 = state["p1"]
            rx0 = max(0, min(W, int(round(min(x0, x1)))))
            ry0 = max(0, min(H, int(round(min(y0, y1)))))
            rx1 = max(0, min(W, int(round(max(x0, x1)))))
            ry1 = max(0, min(H, int(round(max(y0, y1)))))
            box = (rx0, ry0, rx1 - rx0, ry1 - ry0)
            break
        elif key in (ord("c"), ord("C")):
            state["p0"] = state["p1"] = None
        elif key in (ord("r"), ord("R")):
            state["zoom"], state["ox"], state["oy"] = 1.0, 0.0, 0.0
        elif key == 27:  # ESC
            raise RuntimeError("Cancelled")

    cv2.destroyWindow(win)
    x, y, w, h = box
    print(f"{label}: ({x}, {y}, {w}, {h})  aspect={w/h if h else 0:.3f}")
    return box

top_box = pick_box("TOP_BOX")
bot_box = pick_box("BOT_BOX")
cv2.destroyAllWindows()
print(f"\nTOP_BOX = {top_box}\nBOT_BOX = {bot_box}")