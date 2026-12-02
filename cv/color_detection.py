from pathlib import Path
import sys
import cv2
from ultralytics import YOLO



# Built from this file's own location, so it works no matter where the script is run from
MODEL_PATH = str(Path(__file__).resolve().parent / "models" / "v1" / "best.pt")
# only green and yellow for now
COLOR_VALUES = {
    "green": (0, 128, 0),
    "yellow": (128, 128, 0)
}

# Which point of each stone's bounding box is converted to ice coordinates:
# "center" (middle of the box) or "bottom" (middle of the box's bottom edge).
# The calibration is exact only for points ON the ice, and the box center sits above it,
# so "bottom" may be more accurate. Compare against known stone positions to decide.
STONE_POINT = "center"

_model = None  # loaded on first use, then reused for every image

def set_model_path(path):
    """Set the path to the YOLO model."""
    global MODEL_PATH, _model
    MODEL_PATH = path
    _model = None  # force a reload from the new path

def add_color(name, rgb):
    """Add a new color to the COLOR_VALUES dictionary."""
    if name in COLOR_VALUES:
        raise ValueError(f"Color '{name}' already exists.")
    if not (isinstance(rgb, tuple) and len(rgb) == 3 and all(0 <= val <= 255 for val in rgb)):
        raise ValueError("RGB value must be a tuple of three integers between 0 and 255.")
    COLOR_VALUES[name] = rgb

def remove_color(name):
    """Remove a color from the COLOR_VALUES dictionary."""
    if name not in COLOR_VALUES:
        raise ValueError(f"Color '{name}' does not exist.")
    del COLOR_VALUES[name]

def color_detection(rgb):
    """Return the named color closest to an RGB value."""
    # iterate over COLOR_VALUES and return the color with the minimum Euclidean distance to the input RGB value
    # need to ask Andy about how curling.gg API wants data to be inputted, but this is working for the time being
    return min(
        COLOR_VALUES,
        key=lambda name: sum(
            (value - ref) ** 2
            for value, ref in zip(rgb, COLOR_VALUES[name])
        ),
    )


def _get_model():
    """Load the YOLO model once and reuse it."""
    global _model
    if _model is None:
        _model = YOLO(MODEL_PATH)
    return _model


def detect_stones(image):
    """Find the stones in one image and name each one's color.

    image: an OpenCV image (NumPy array, BGR), e.g. from frame_loader.load_image.
    Nothing is displayed or saved.

    Returns a list with one dictionary per stone:
        {"color": "green",
         "point_px": [x, y],             # pixel to convert to ice coordinates (see STONE_POINT)
         "box": [x1, y1, x2, y2]}        # YOLO bounding box in pixels

    The color rule is the same as predict_and_display: the color closest to the
    pixel at the center of the bounding box.
    """
    result = _get_model().predict(source=image, verbose=False)[0]
    height, width = image.shape[:2]

    stones = []
    for x1, y1, x2, y2 in result.boxes.xyxy.tolist():
        center_x = (x1 + x2) / 2
        center_y = (y1 + y2) / 2

        # center pixel of the box (kept inside the image), OpenCV order is blue, green, red
        col = min(max(int(center_x), 0), width - 1)
        row = min(max(int(center_y), 0), height - 1)
        blue, green, red = image[row, col]
        color_name = color_detection((int(red), int(green), int(blue)))

        point = [center_x, y2] if STONE_POINT == "bottom" else [center_x, center_y]
        stones.append({
            "color": color_name,
            "point_px": point,
            "box": [x1, y1, x2, y2],
        })
    return stones


def predict_and_display(image_path):
    """Predict objects and their color based on the center pixel of the bounding box, and display the annotated image."""
    # could make this so we feed in a list of images to improve performance
    model = YOLO(MODEL_PATH)
    result = model.predict(source=image_path)[0] # returns a list of results, we take the first one since we only have one image
    annotated_image = result.plot()

    for box in result.boxes.xyxy.tolist():
        # get the center pixel of the bounding box
        x1, y1, x2, y2 = map(int, box)
        center_x = (x1 + x2) // 2
        center_y = (y1 + y2) // 2

        # get the RGB value of the center pixel
        blue, green, red = result.orig_img[center_y, center_x]
        rgb = (int(red), int(green), int(blue))

        # get closest color from COLOR_VALUES and box rock in that color
        color_name = color_detection(rgb)
        border_bgr = tuple(reversed(COLOR_VALUES[color_name]))
        cv2.rectangle(
            annotated_image,
            (x1, y1),
            (x2, y2),
            border_bgr,
            thickness=3,
        )
        print(f"Center pixel RGB {rgb}: {color_name}")
    # TODO: return annotated image
    cv2.imshow("Rock Detection with Colors", annotated_image)
    cv2.waitKey(0)
    cv2.destroyAllWindows()


# if __name__ == "__main__":
#     if len(sys.argv) != 2:
#         raise SystemExit("Error: Usage is python color_detection_testing.py <image-path>")

#     predict_and_display(sys.argv[1])
