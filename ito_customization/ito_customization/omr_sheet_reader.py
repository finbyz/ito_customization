"""Read the darkened circles of an ITO answer sheet with image processing only (no AI, no cost).

The sheet carries 59 black timing marks down each side. They give an exact grid: 48 columns from the
left marks to the right marks, and one row per mark. Every circle sits on a known point of that grid,
so once the marks are found the page can be straightened and each circle measured. The reading is used
to check, and where they differ to overrule, what the AI read.
"""

import cv2
import numpy as np

MARKS = 59           # timing marks on each side
GRID_COLUMNS = 48    # grid steps between the left and the right marks
CELL = 24            # pixels per grid step in the straightened page
PAD = 2 * CELL
QUESTIONS = 50
OPTIONS = "ABCD"
LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
DIGITS = "0123456789"

FILLED = 0.60        # share of dark ink inside a circle that counts as darkened
FAINT = 0.38         # between FAINT and FILLED: partly filled or erased, a person must look

SUBJECTS_11 = ("ISO", "IMO", "EIO", "GKIO", "ICO", "NSSO", "NLRO", "NHO", "CIO", "ABACUS", "ASTRONOMY")
SUBJECTS_8 = ("ISO", "IMO", "GKIO", "EIO", "ICO", "NSSO", "NHO", "NLRO")

# The printed versions differ only in the subject, gender and class 11-12 boxes: (column, row).
LAYOUTS = {
	"2026-27": {
		"subject": {code: (15.0, 22.60 + 0.735 * i) for i, code in enumerate(SUBJECTS_11)},
		"gender": {"Male": (10.6, 32.85), "Female": (10.6, 33.77)},
		"stream": {"Mathematics": (16.0, 32.80), "Biology": (16.0, 33.88)},
	},
	"11 subjects": {
		"subject": {code: (15.0, 23.0 + i) for i, code in enumerate(SUBJECTS_11)},
		"stream": {"Mathematics": (32.0, 16.0), "Biology": (32.0, 17.0)},
	},
	"8 subjects": {
		"subject": {code: (14.0, 23.0 + i) for i, code in enumerate(SUBJECTS_8)},
		"gender": {"Male": (10.6, 32.85), "Female": (10.6, 33.77)},
	},
}


def column(x, row, values):
	return {value: (x, row + i) for i, value in enumerate(values)}


# Each field is a list of circle columns, read left to right; one character per column.
FIELDS = {
	"school_code": [column(x, 10, LETTERS) for x in (3, 5)] + [column(x, 10, DIGITS) for x in (7, 9, 11, 13)],
	"class": [column(16, 10, "01"), column(18, 10, DIGITS)],
	"serial_no": [column(x, 10, DIGITS) for x in (21, 23, 25)],
	"percentage": [column(x, 24, DIGITS) for x in (18, 20, 22)],
	"grade": [column(25, 24, "ABCDEFGHIJ")],
	"mobile_no": [column(x, 24, DIGITS) for x in range(28, 47, 2)],
}
ANSWERS = {
	q + 1: {option: (4 + 9 * (q // 10) + 2 * i, 37 + 2 * (q % 10)) for i, option in enumerate(OPTIONS)}
	for q in range(QUESTIONS)
}


def read_sheet(image: bytes) -> dict | None:
	"""Read every circle, or return None when this is not the front of an answer sheet.

	Keys: turn (clockwise degrees applied to make the page upright), layout, answers {1..50: "B"},
	unclear_answers [question numbers], one entry per name in FIELDS plus subject, gender and stream,
	and unclear_fields."""
	pixels = cv2.imdecode(np.frombuffer(image, np.uint8), cv2.IMREAD_COLOR)
	if pixels is None:
		return None
	for turn in (0, 90, 180, 270):
		turned = np.rot90(pixels, -turn // 90) if turn else pixels
		corners = find_corners(np.ascontiguousarray(turned))
		if corners is not None:
			page = straighten(np.ascontiguousarray(turned), corners)
			return {"turn": turn, **measure(page)}
	return None


def find_corners(pixels):
	"""Centres of the first and last timing mark on each side, or None."""
	height, width = pixels.shape[:2]
	factor = 2200 / max(height, width)
	small = cv2.resize(pixels, None, fx=factor, fy=factor, interpolation=cv2.INTER_AREA if factor < 1 else cv2.INTER_CUBIC)
	height, width = small.shape[:2]
	if height < width:
		return None
	darkest = small.max(axis=2)  # pink print stays bright in at least one channel, black does not
	binary = cv2.adaptiveThreshold(darkest, 1, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY_INV, 101, 40)
	_, _, stats, centres = cv2.connectedComponentsWithStats(binary)
	marks, squares = [], []
	for (x, y, w, h, area), (cx, cy) in zip(stats[1:], centres[1:]):
		if area < 0.7 * w * h or not 0.0025 * height < h < 0.010 * height:
			continue
		if 1.9 < w / h < 4.2 and 0.010 * width < w < 0.028 * width:
			marks.append((cx, cy))
		elif 0.7 < w / h < 1.4:
			squares.append((cx, cy))
	left, right = side_marks(marks, width, "left"), side_marks(marks, width, "right")
	if left is None or right is None:
		return None
	# Only the left marks have a small square beside the first and the last one; this tells an
	# upright page from one that is upside down.
	step = (left[1][1] - left[0][1]) / (MARKS - 1)
	beside = lambda end, sign: any(
		0.4 * step < sign * (x - end[0]) < 1.6 * step and abs(y - end[1]) < 0.5 * step for x, y in squares
	)
	upright = beside(left[0], 1) + beside(left[1], 1)
	turned = beside(right[0], -1) + beside(right[1], -1)
	if turned > upright:
		return None
	return np.array([left[0], right[0], right[1], left[1]], np.float32) / factor


def side_marks(marks, width, side):
	"""First and last centre of the evenly spaced run of marks on one side. A few marks may be
	missing (torn edge, pen stroke), so the row number of each mark comes from its distance."""
	points = np.array([m for m in marks if (m[0] < 0.16 * width if side == "left" else m[0] > 0.84 * width)])
	if len(points) < MARKS * 0.8:
		return None
	points = points[np.argsort(points[:, 1])]
	points = points[np.abs(points[:, 0] - np.median(points[:, 0])) < 0.03 * width]
	step = np.median(np.diff(points[:, 1]))
	rows = np.round((points[:, 1] - points[0, 1]) / step)
	for _ in range(2):
		slope, start = np.polyfit(rows, points[:, 1], 1)
		rows = np.round((points[:, 1] - start) / slope)
	if len(points) < MARKS * 0.8 or rows[-1] - rows[0] != MARKS - 1:
		return None
	y = np.polyfit(rows, points[:, 1], 1)
	x = np.polyfit(rows, points[:, 0], 1)
	return [(float(np.polyval(x, r)), float(np.polyval(y, r))) for r in (rows[0], rows[-1])]


def straighten(pixels, corners):
	right, bottom = PAD + GRID_COLUMNS * CELL, PAD + (MARKS - 1) * CELL
	target = np.array([[PAD, PAD], [right, PAD], [right, bottom], [PAD, bottom]], np.float32)
	matrix = cv2.getPerspectiveTransform(corners, target)
	return cv2.warpPerspective(pixels, matrix, (right + PAD, bottom + PAD), flags=cv2.INTER_AREA)


def measure(page) -> dict:
	red = page[:, :, 2]  # the pink print is bright in the red channel; pencil and pen are dark
	paper = cv2.morphologyEx(red, cv2.MORPH_CLOSE, np.ones((41, 41), np.uint8))
	ink = (red.astype(np.int16) < paper.astype(np.int16) * 0.72).astype(np.uint8)
	printed = page.min(axis=2)
	layout = find_layout(printed)
	unclear_fields = []
	# On black and white scans the printed letter inside a circle counts as ink too. Most circles on a
	# sheet are empty, so the middle value is what an empty circle looks like on this scan.
	empty = float(np.median([fill(ink, *point) for circles in ANSWERS.values() for point in circles.values()]))

	def pick(circles):
		values = {value: (fill(ink, *point) - empty) / (1 - empty) for value, point in circles.items()}
		marked = [value for value, share in values.items() if share >= FILLED]
		faint = [value for value, share in values.items() if FAINT <= share < FILLED]
		return marked, faint

	result = {"layout": layout, "answers": {}, "unclear_answers": []}
	for question, circles in ANSWERS.items():
		marked, faint = pick(circles)
		result["answers"][question] = "".join(marked)
		if faint:
			result["unclear_answers"].append(question)
	for name, columns in FIELDS.items():
		value = ""
		for circles in columns:
			marked, faint = pick(circles)
			value += marked[0] if len(marked) == 1 else "?"
			if (len(marked) > 1 or faint) and name not in unclear_fields:
				unclear_fields.append(name)
		result[name] = "" if set(value) == {"?"} else value
	for name in ("subject", "gender", "stream"):
		marked, faint = pick(LAYOUTS[layout].get(name, {})) if layout else ([], [])
		result[name] = marked[0] if len(marked) == 1 else ""
		if len(marked) > 1 or faint:
			unclear_fields.append(name)
	result["unclear_fields"] = unclear_fields
	return result


def fill(ink, x, y) -> float:
	"""Share of ink inside one circle. The circle is allowed to sit a few pixels off its grid point."""
	radius = 6
	cx, cy = PAD + x * CELL, PAD + y * CELL
	best = 0.0
	for dx in (-3, 0, 3):
		for dy in (-3, 0, 3):
			left, top = round(cx + dx) - radius, round(cy + dy) - radius
			best = max(best, float(ink[top:top + 2 * radius + 1, left:left + 2 * radius + 1][DISC].mean()))
	return best


DISC = np.hypot(*np.mgrid[-6:7, -6:7]) <= 6


def ring(printed, x, y) -> float:
	"""How clearly a printed circle outline is seen around this point."""
	cx, cy = PAD + x * CELL, PAD + y * CELL
	angles = np.linspace(0, 2 * np.pi, 24, endpoint=False)
	best = 0.0
	for radius in (7, 8, 9, 10):
		for dx in (-1, 0, 1):
			for dy in (-1, 0, 1):
				at = lambda r: printed[
					np.round(cy + dy + r * np.sin(angles)).astype(int), np.round(cx + dx + r * np.cos(angles)).astype(int)
				].astype(float)
				best = max(best, float(np.median(at(radius + 3) - at(radius))))
	return best


def find_layout(printed) -> str | None:
	scores = {name: np.mean([ring(printed, *point) for point in parts["subject"].values()]) for name, parts in LAYOUTS.items()}
	best = max(scores, key=scores.get)
	return best if scores[best] > 8 else None
