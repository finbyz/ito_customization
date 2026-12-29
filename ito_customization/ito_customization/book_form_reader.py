"""Recognise the printed book order forms on a scan and find the boxes that have writing, without AI.

The forms are fixed prints, so every page is found by comparing it with stored print features of the
blank forms (form_templates/book_order_forms.npz). That gives the page type and its exact position,
whichever way it was scanned, also when two pages were scanned as one spread. The page is then
straightened and each "copies" box is checked for ink. Numbers are not read here: that is the work of
the AI, and the boxes with ink tell whether it put them in the right place.

All positions are PDF points on one A4 page of the client's 2026-27 forms. For a new print of a form,
run build_templates() on the new PDFs and correct the positions in TABLES and LC_ROWS / LC_COLUMNS.
Schools also send the print of an earlier year. It is recognised by the same features, and where its
tables stand elsewhere (EARLIER_TABLES) the ruled lines on the scan tell which print it is.
"""

from functools import lru_cache, partial
from pathlib import Path

import cv2
import numpy as np

TEMPLATE_FILE = Path(__file__).parent / "form_templates" / "book_order_forms.npz"
PAGE = (595.3, 841.9)      # A4 in points
SCALE = 2.6                # pixels per point of a straightened page
SEARCH_SIDE = 2000         # long side of the scan while searching for print features
TEMPLATE_FEATURES = 1200
MIN_FOUND = 0.22           # share of the printed features that must be found back at their place
MIN_LIKELY = 0.14          # enough when the ruled lines of the tables are also where they should be
CUT_SCALE = 4.0            # pixels per point of a single table that is read again
TOTALS = 32                # height in points of the two lines with totals below a table
CLASS_COLUMN = 33          # width in points of the column left of the copies boxes, with its edge
INK = 0.17                 # how much darker than the paper around it a pen or pencil stroke is
MIN_LINES = 0.6            # share of a table's ruled lines that must be visible

# Page types: what each printed page is. Covers carry no order data.
COVERS = ("school_cover", "lc_cover", "lc_back")
SPREADS = {  # page type: (PDF of the client, page index, right half of the A3 sheet)
	"school_cover": ("school", 0, 1), "school_details": ("school", 0, 0),
	"school_books_1": ("school", 1, 0), "school_books_2": ("school", 1, 1),
	"lc_cover": ("lc", 0, 0), "lc_order": ("lc", 1, 0), "lc_payment": ("lc", 2, 0), "lc_back": ("lc", 3, 0),
}

WB, SG, PYP, TB, LC_WB = "practice_workbook_110", "student_guide_220", "prev_year_paper_160", "text_book", "work_book"

# (subject code, book field, classes, left and right edge of the copies box, top of the first row, row height)
_LEFT = ((WB, 88.5, 217.4, 12), (SG, 248.7, 377.6, 10), (PYP, 408.9, 537.8, 10))
_COLUMNS = ((80.5, 171.9), (204.9, 296.3), (329.4, 420.8), (453.8, 545.2))
TABLES = {
	"school_books_1": [
		(subject, book, range(1, last + 1), x0, x1, top, 12.61)
		for subject, top in (("ISO", 142.8), ("IMO", 393.9), ("EIO", 645.0))
		for book, x0, x1, last in _LEFT
	],
	"school_books_2": [
		(subject, book, classes, *_COLUMNS[column], top, 13.12)
		for subject, book, classes, column, top in (
			("GKIO", WB, range(1, 11), 0, 158.9), ("GKIO", SG, range(1, 11), 1, 158.9),
			("GKIO", PYP, range(1, 11), 2, 158.9), ("CIO", WB, range(11, 13), 3, 158.9),
			("ICO", WB, range(1, 11), 0, 411.4), ("ICO", PYP, range(1, 11), 1, 411.4),
			("NSSO", WB, range(1, 11), 2, 411.4), ("NSSO", PYP, range(1, 11), 3, 411.4),
			("IDO", WB, range(1, 11), 0, 663.9), ("NESO", WB, range(1, 11), 1, 663.9),
			("NHO", WB, range(1, 11), 2, 663.9), ("NLRO", WB, range(1, 11), 3, 663.9),
		)
	],
}
# The print before 2026-27: EIO is narrower and has the Abacus Olympiad beside it, the rest is the same.
EARLIER_TABLES = {
	"school_books_1": [
		*(table for table in TABLES["school_books_1"] if table[0] != "EIO"),
		("EIO", WB, range(1, 13), 86.5, 181.9, 642.3, 12.69), ("EIO", SG, range(1, 11), 211.5, 306.2, 642.3, 12.69),
		("EIO", PYP, range(1, 11), 335.8, 431.2, 642.3, 12.69), ("AO", WB, range(1, 11), 463.8, 555.0, 662.7, 13.15),
	],
}
PRINTED_PRICES = {WB: 110, SG: 220, PYP: 160}
LC_ROWS = ("LCMO", "LCEO", "LCEVSO", "LCHO", "LCDO", "LCAO")
LC_COLUMNS = {
	("Nursery", TB): (260.9, 312.6), ("Nursery", LC_WB): (312.6, 364.4),
	("Junior KG", TB): (364.4, 416.1), ("Junior KG", LC_WB): (416.1, 467.9),
	("Senior KG", TB): (467.9, 519.6), ("Senior KG", LC_WB): (519.6, 571.4),
}
LC_NOT_AVAILABLE = {("LCDO", TB), ("LCAO", TB)}


@lru_cache(maxsize=1)
def order_boxes() -> dict:
	"""{page type: [table, ...]}, a table being its boxes {(subject, book, class): (x0, y0, x1, y1)}."""
	pages = {page: _boxes_of(tables) for page, tables in TABLES.items()}
	pages["lc_order"] = [{
		(subject, book, class_name): (x0, 553.3 + i * 16.86, x1, 553.3 + (i + 1) * 16.86)
		for i, subject in enumerate(LC_ROWS)
		for (class_name, book), (x0, x1) in LC_COLUMNS.items()
		if (subject, book) not in LC_NOT_AVAILABLE
	}]
	return pages


@lru_cache(maxsize=1)
def earlier_boxes() -> dict:
	return {page: _boxes_of(tables) for page, tables in EARLIER_TABLES.items()}


def _boxes_of(tables) -> list[dict]:
	return [
		{(subject, book, str(number)): (x0, top + i * height, x1, top + (i + 1) * height) for i, number in enumerate(classes)}
		for subject, book, classes, x0, x1, top, height in tables
	]


@lru_cache(maxsize=1)
def all_boxes() -> tuple:
	"""Every (subject, book, class) that any print of the forms has, in the order of the forms."""
	pages = (order_boxes().get(page, []) + earlier_boxes().get(page, []) for page in SPREADS)
	return tuple(dict.fromkeys(key for tables in pages for table in tables for key in table))


def find_pages(image: bytes) -> list[dict]:
	"""The printed form pages on one scanned image, left to right: page type, straightened image (JPEG)
	and, for a page with order tables, the state of every box: "ink", "empty", "unsure", or "unknown" when
	the lines of that table were not found. The totals below its tables are then
	covered on the image: an AI that sees them makes the numbers fit. "dpi" is the resolution of the scan,
	cut(subject, book) gives one table enlarged, totals([(subject, book), ...]) only the written totals,
	and total_lines tells for which tables something is written on both lines, be it a number or a dash."""
	scan = cv2.imdecode(np.frombuffer(image, np.uint8), cv2.IMREAD_COLOR)
	if scan is None:
		return []
	points, descriptors = _features(scan)
	if len(points) < 50:
		return []

	matches = []
	for page_type, (printed, printed_descriptors) in _templates().items():
		placed = _place(printed, printed_descriptors, points, descriptors)
		if placed and (placed[0] >= MIN_FOUND or _has_tables(scan, page_type, placed[1])):
			matches.append((placed[0], page_type, placed[1]))
	# Forms share parts, such as the bank details: on one spot of the scan only the best match counts.
	found = []
	for score, page_type, transform in sorted(matches, key=lambda match: -match[0]):
		corners = _project(np.array([(0, 0), (PAGE[0], 0), PAGE, (0, PAGE[1])]), transform)
		if not any(_overlap(corners, other["corners"]) > 0.25 for other in found):
			found.append({"page_type": page_type, "score": round(score, 2), "corners": corners, "transform": transform})
	found += _other_halves(found, points, descriptors, scan.shape)

	pages = []
	for page in found:
		transform = page.pop("transform")
		straight = _straighten(scan, transform)
		tables, page["boxes"] = _find_boxes(straight, page["page_type"])
		page["dpi"] = round(72 * np.linalg.norm(page["corners"][1] - page["corners"][0]) / PAGE[0])
		if page["boxes"] and page["page_type"] in TABLES:
			page["cut"] = partial(_cut_table, scan, transform, tables)
			page["totals"] = partial(_list_totals, scan, transform, tables)
			depth = _ink_depth(straight)
			page["total_lines"] = {next(iter(table))[:2] for table in tables if _totals_are_written(depth, _totals_area(table, tables))}
			for table in tables:
				x0, y0, x1, y1 = _totals_area(table, tables)
				straight[round(y0 * SCALE):round(y1 * SCALE), round(x0 * SCALE):round(x1 * SCALE)] = 255
		page["image"] = _jpeg(straight)
		pages.append(page)
	order = list(SPREADS)
	return sorted(pages, key=lambda page: order.index(page["page_type"]))


def _straighten(scan, transform, area=(0, 0, *PAGE), scale=SCALE):
	"""An area of the page, given in points, as it was printed. Small scans are enlarged smoothly."""
	x0, y0, x1, y1 = area
	to_scan = transform @ np.array([[1 / scale, 0, x0], [0, 1 / scale, y0], [0, 0, 1.0]])
	return cv2.warpPerspective(
		scan, to_scan, (round((x1 - x0) * scale), round((y1 - y0) * scale)),
		flags=cv2.INTER_CUBIC | cv2.WARP_INVERSE_MAP, borderValue=(255, 255, 255),
	)


def _jpeg(image) -> bytes:
	return cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 88])[1].tobytes()


def _cut_table(scan, transform, tables, subject, book) -> bytes | None:
	"""One table with its class column and heading, without the totals, larger than on the page."""
	boxes = list(next(table for table in tables if next(iter(table))[:2] == (subject, book)).values())
	area = (boxes[0][0] - CLASS_COLUMN, boxes[0][1] - 48, boxes[0][2] + 3, boxes[-1][3] + 1)
	return _jpeg(_straighten(scan, transform, area, CUT_SCALE))


def _totals_area(table, tables) -> tuple:
	(subject, *_rest), (x0, _y0, x1, _y1) = next(iter(table.items()))
	# Class 11 and 12 are printed NA for some books; the totals are below the longest table beside it.
	bottom = max(box[3] for other in tables for key, box in other.items() if key[0] == subject)
	return x0 - CLASS_COLUMN, bottom + 1, x1 + 1, bottom + TOTALS


def _list_totals(scan, transform, tables, keys) -> bytes:
	"""The lines Total no of Copies and Total Amount of the given tables below each other, each with
	the subject code and the book (WB, SG or PYP) printed beside it."""
	rows, short = [], {WB: "WB", SG: "SG", PYP: "PYP"}
	for table in tables:
		subject, book, _class = next(iter(table))
		if (subject, book) in keys:
			x0, y0, x1, y1 = _totals_area(table, tables)
			strip = _straighten(scan, transform, (x0, y0 - 2, x1 + 2, y1), CUT_SCALE)
			row = np.full((strip.shape[0] + 16, 1000, 3), 255, np.uint8)
			cv2.putText(row, f"{subject} {short[book]}", (12, row.shape[0] // 2 + 12), cv2.FONT_HERSHEY_SIMPLEX, 1.2, (0, 0, 0), 3, cv2.LINE_AA)
			row[8:8 + strip.shape[0], 260:260 + strip.shape[1]] = strip[:, :740]
			row[-2:] = 0
			rows.append(row)
	return _jpeg(np.vstack(rows))


def _has_tables(scan, page_type, transform) -> bool:
	return bool(_find_boxes(_straighten(scan, transform), page_type)[1])


def _other_halves(found, points, descriptors, shape) -> list[dict]:
	"""The other half of an A3 sheet when only one half was recognised, so that no order is lost."""
	added = []
	types = {page["page_type"] for page in found}
	height, width = shape[:2]
	for page in found:
		form, page_index, right_half = SPREADS[page["page_type"]]
		partner = next((name for name, place in SPREADS.items() if form == "school" and place == (form, page_index, 1 - right_half)), None)
		if not partner or partner in types or partner in COVERS:
			continue
		step = PAGE[0] if right_half == 0 else -PAGE[0]
		transform = page["transform"] @ np.array([[1, 0, step], [0, 1, 0], [0, 0, 1.0]])
		if not _is_page(transform):
			continue
		corners = _project(np.array([(0, 0), (PAGE[0], 0), PAGE, (0, PAGE[1])]), transform)
		image_area = np.array([(0, 0), (width, 0), (width, height), (0, height)], np.float32)
		if _overlap(corners, image_area) < 0.8:
			continue  # that half was not scanned
		printed, printed_descriptors = _templates()[partner]
		placed = _refine(transform, printed, printed_descriptors @ descriptors.T, points)
		if placed:
			transform = placed[1]
			corners = _project(np.array([(0, 0), (PAGE[0], 0), PAGE, (0, PAGE[1])]), transform)
		added.append({"page_type": partner, "score": round(placed[0], 2) if placed else 0, "corners": corners, "transform": transform})
	return added


# --------------------------------------------------------------------------------------------------
# Finding the page
# --------------------------------------------------------------------------------------------------


@lru_cache(maxsize=1)
def _templates() -> dict:
	with np.load(TEMPLATE_FILE) as stored:
		return {
			page_type: (stored[f"{page_type}_points"].astype(np.float32), _normalise(stored[f"{page_type}_features"]))
			for page_type in SPREADS
		}


def _features(image, count=9000):
	grey = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
	zoom = SEARCH_SIDE / max(grey.shape)
	grey = cv2.resize(grey, None, fx=zoom, fy=zoom, interpolation=cv2.INTER_AREA if zoom < 1 else cv2.INTER_LINEAR)
	keypoints, descriptors = cv2.SIFT_create(nfeatures=count).detectAndCompute(grey, None)
	if descriptors is None:
		return np.zeros((0, 2), np.float32), None
	return np.array([keypoint.pt for keypoint in keypoints], np.float32) / zoom, _normalise(descriptors)


def _normalise(descriptors):
	descriptors = descriptors.astype(np.float32)
	return np.sqrt(descriptors / (descriptors.sum(axis=1, keepdims=True) + 1e-7))


def _place(printed, printed_descriptors, points, descriptors):
	"""(share of the print found back, transform from points on the page to pixels on the scan) or None."""
	similarity = printed_descriptors @ descriptors.T
	best_two = np.argpartition(-similarity, 1, axis=1)[:, :2]
	rows = np.arange(len(printed))
	first, second = (similarity[rows, best_two[:, i]] for i in (0, 1))
	best = np.where(first >= second, best_two[:, 0], best_two[:, 1])
	distance = np.sqrt(np.maximum(0, 2 - 2 * np.maximum(first, second)))
	runner_up = np.sqrt(np.maximum(1e-9, 2 - 2 * np.minimum(first, second)))
	good = distance < 0.82 * runner_up
	if good.sum() < 12:
		return None
	pairs = printed[good], points[best[good]]
	guesses = [cv2.findHomography(*pairs, cv2.USAC_MAGSAC, 8, maxIters=5000, confidence=0.999)[0], *_flat_guesses(*pairs)]
	placed = [place for guess in guesses if (place := _refine(guess, printed, similarity, points))]
	placed = max(placed, key=lambda place: place[0], default=None)
	return placed if placed and placed[0] >= MIN_LIKELY else None


def _flat_guesses(printed, points):
	"""Positions of a page that lies flat, only moved, turned and scaled. On a small or poor scan the
	tables that look alike mislead the free search, and this simpler one still finds the page."""
	left = np.ones(len(printed), bool)
	for _attempt in range(4):
		if left.sum() < 12:
			return
		tried = np.flatnonzero(left)
		flat, inliers = cv2.estimateAffinePartial2D(printed[tried], points[tried], ransacReprojThreshold=6, maxIters=5000, confidence=0.999)
		if flat is None:
			return
		left[tried[inliers.ravel() > 0]] = False
		yield np.vstack([flat, [0, 0, 1]])


def _refine(transform, printed, similarity, points):
	"""Correct a first guess of the position; also returns the share of the print that was found back."""
	rows = np.arange(len(printed))
	# Look for every printed feature where it should be. Tables that look alike no longer matter,
	# and a wrong first guess is recognised because almost nothing is found back.
	for radius in (14, 7, 4):
		if transform is None or not _is_page(transform):
			return None
		expected = _project(printed, transform)
		unit = np.sqrt(abs(np.linalg.det(transform[:2, :2])))  # scan pixels per point, about
		near = np.linalg.norm(expected[:, None] - points[None], axis=2) < radius * unit
		candidates = np.where(near, similarity, -1)
		best = candidates.argmax(axis=1)
		kept = candidates[rows, best] > 0.8
		if kept.sum() < 12:
			return None
		transform, inliers = cv2.findHomography(printed[kept], points[best[kept]], cv2.USAC_MAGSAC, 2.5 * unit, maxIters=3000, confidence=0.999)
	if transform is None or not _is_page(transform):
		return None
	return float(inliers.sum()) / len(printed), transform


def _is_page(transform) -> bool:
	"""The four corners still form something like an A4 page, not a folded or mirrored one."""
	corners = _project(np.array([(0, 0), (PAGE[0], 0), PAGE, (0, PAGE[1])]), transform)
	if not np.isfinite(corners).all():
		return False
	edges = np.roll(corners, -1, axis=0) - corners
	turns = edges[:, 0] * np.roll(edges[:, 1], -1) - edges[:, 1] * np.roll(edges[:, 0], -1)
	top, right, bottom, left = np.linalg.norm(edges, axis=1)
	if (turns <= 0).any() or min(top, right, bottom, left) < 200:
		return False
	return max(top, bottom) / min(top, bottom) < 1.5 and max(left, right) / min(left, right) < 1.5 and 1.0 < (left + right) / (top + bottom) < 2.0


def _project(points, transform):
	return cv2.perspectiveTransform(np.asarray(points, np.float32).reshape(-1, 1, 2), transform).reshape(-1, 2)


def _overlap(a, b) -> float:
	area = cv2.intersectConvexConvex(a.astype(np.float32), b.astype(np.float32))[0]
	return area / min(cv2.contourArea(a.astype(np.float32)), cv2.contourArea(b.astype(np.float32)))


# --------------------------------------------------------------------------------------------------
# Boxes with writing
# --------------------------------------------------------------------------------------------------


def _find_boxes(straight, page_type) -> tuple[list | None, dict | None]:
	"""(tables, state of their boxes) of the print whose lines fit best; the states are None for a page
	without tables or when the ruled lines are not where they should be."""
	prints = [tables for tables in (order_boxes().get(page_type), earlier_boxes().get(page_type)) if tables]
	read = [(tables, _read_boxes(straight, tables)) for tables in prints]
	known = lambda states: sum(state != "unknown" for state in (states or {}).values()) / max(1, len(states or {}))
	return max(read, key=lambda one: known(one[1]), default=(None, None))


def _ink_depth(straight):
	"""How much darker than the paper around it every point is: 0 is paper, 1 is black."""
	# The darkest channel shows blue, black and red ink alike.
	dark = straight.min(axis=2).astype(np.float32)
	# Paper and coloured table backgrounds, with shadows, are what is left when thin strokes are closed.
	size = round(9 * SCALE) | 1
	paper = cv2.GaussianBlur(cv2.morphologyEx(dark, cv2.MORPH_CLOSE, np.ones((size, size), np.uint8)), (size, size), 0)
	return np.clip(paper - dark, 0, None) / np.maximum(paper, 60)


def _totals_are_written(depth, area) -> bool:
	"""Whether both lines have ink right of their printed text."""
	x0, y0, x1, y1 = area
	middle, left = (y0 + y1) / 2, x0 + (x1 - x0) * 0.70
	lines = ((y0 + 3, middle - 2), (middle + 2, y1 - 4))
	return all(
		(depth[round(top * SCALE):round(bottom * SCALE), round(left * SCALE):round((x1 - 4) * SCALE)] > INK).sum() / SCALE**2 > 2.0
		for top, bottom in lines
	)


def _read_boxes(straight, tables) -> dict | None:
	"""State of every box, or None when most ruled lines are not where they should be."""
	depth = _ink_depth(straight)
	states = {}
	for table in tables:
		shift = _line_shift(depth, table)
		if shift is None:
			states.update(dict.fromkeys(table, "unknown"))
			continue
		amounts = {}
		for key, (x0, y0, x1, y1) in table.items():
			# Inside the box only: the lines, and strokes of the neighbours that cross them, stay out.
			top, bottom = y0 + shift[0] + (y1 - y0) * 0.22, y0 + shift[0] + (y1 - y0) * 0.78
			left, right = x0 + shift[1] + 3, x1 + shift[1] - 3
			box = depth[round(top * SCALE):round(bottom * SCALE), round(left * SCALE):round(right * SCALE)]
			amounts[key] = float((box > INK).sum()) / SCALE**2  # square points of ink
		for key, amount in amounts.items():
			states[key] = "ink" if amount > 3.0 else "empty" if amount < 0.8 else "unsure"
	return states if sum(state != "unknown" for state in states.values()) > len(states) / 2 else None


def _line_shift(depth, table) -> tuple[float, float] | None:
	"""How far the ruled lines of a table are off, in points: (down, right)."""
	boxes = list(table.values())
	x0, x1 = min(box[0] for box in boxes), max(box[2] for box in boxes)
	y0, y1 = min(box[1] for box in boxes), max(box[3] for box in boxes)
	levels = sorted({round(box[1], 1) for box in boxes} | {round(box[3], 1) for box in boxes})
	sides = sorted({box[0] for box in boxes} | {box[2] for box in boxes})
	reach = np.arange(-4, 4.01, 1 / SCALE)
	down = _best_shift(depth, levels, reach, (x0 + 4, x1 - 4), horizontal=True)
	right = _best_shift(depth, sides, reach, (y0 + 2, y1 - 2), horizontal=False)
	return None if down is None or right is None else (down, right)


def _best_shift(depth, lines, reach, span, horizontal) -> float | None:
	a, b = round(span[0] * SCALE), round(span[1] * SCALE)
	profile = np.median(depth[:, a:b], axis=1) if horizontal else np.median(depth[a:b, :], axis=0)
	strength = np.array([
		[profile[max(0, round((line + shift) * SCALE) - 1): round((line + shift) * SCALE) + 2].max(initial=0) for line in lines]
		for shift in reach
	])
	visible = (strength > 0.05).mean(axis=1)
	total = np.minimum(strength, 0.25).sum(axis=1) - np.abs(reach) / 250  # nearest one when equal
	best = int(total.argmax())
	return float(reach[best]) if visible[best] >= MIN_LINES else None


# --------------------------------------------------------------------------------------------------
# New forms
# --------------------------------------------------------------------------------------------------


def build_templates(school_pdf: str, little_champ_pdf: str) -> None:
	"""Store the print features of the blank forms. Only features are kept, no image of the form."""
	import fitz

	stored, zoom = {}, 2.0
	for page_type, (form, page_index, right_half) in SPREADS.items():
		with fitz.open(school_pdf if form == "school" else little_champ_pdf) as pdf:
			page = pdf[page_index]
			clip = fitz.Rect(right_half * PAGE[0], 0, (right_half + 1) * PAGE[0], PAGE[1])
			pixmap = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), clip=clip, colorspace=fitz.csGRAY, alpha=False)
		grey = np.frombuffer(pixmap.samples, np.uint8).reshape(pixmap.height, pixmap.width)
		keypoints, descriptors = cv2.SIFT_create(nfeatures=TEMPLATE_FEATURES).detectAndCompute(grey, None)
		stored[f"{page_type}_points"] = np.array([keypoint.pt for keypoint in keypoints], np.float32) / zoom
		stored[f"{page_type}_features"] = descriptors.astype(np.uint8)
	TEMPLATE_FILE.parent.mkdir(exist_ok=True)
	np.savez_compressed(TEMPLATE_FILE, **stored)
