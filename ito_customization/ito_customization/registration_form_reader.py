"""Recognise the printed School Registration Form on a scan and find what is filled in, without AI.

Works as book_form_reader, whose tools for finding and straightening a page are used here: the four
printed pages are found by comparing the scan with stored print features of the blank form, and the
boxes for the number of students and the tick boxes of the exam dates are checked for ink. Reading the
handwriting is the work of the AI; the ink tells whether it put the numbers in the right place.

All positions are PDF points on one A4 page of the client's 2026-27 form. For a new print of the form,
run build_templates() on the new PDF and correct the positions in BLOCKS and the dates in PRINTED_DATES.
"""

from functools import lru_cache, partial
from pathlib import Path

import cv2
import numpy as np

from ito_customization.ito_customization import book_form_reader as base

TEMPLATE_FILE = Path(__file__).parent / "form_templates" / "registration_form.npz"
PAGE, SCALE, CUT_SCALE = base.PAGE, base.SCALE, base.CUT_SCALE
TICK_SIDE = 8.5
TICKED = 2.0               # square points of ink inside a tick box
TICK_REACH = 6             # a bent page moves a tick box this many points from its place
MARGIN = 62                # other prints of the details and payment pages have more lines below

PAGES = {  # page type: (page index in the PDF, right half of the A3 sheet)
	"reg_payment": (0, 0), "reg_details": (0, 1), "reg_exams_1": (1, 0), "reg_exams_2": (1, 1),
}

# Per page: subject, left edge of the block, left and right edge of the students box, top of the first
# row, row height, number of rows, first class, top of the tick boxes and the left edge of the first one.
_FULL, _SHORT = 19.88, 14.91
BLOCKS = {
	"reg_exams_1": [
		("ISO", 14.2, 259.0, 297.1, 153.0, _FULL, 12, 1, 115.7, 127.9), ("IMO", 297.1, 519.0, 557.1, 153.0, _FULL, 12, 1, 115.7, 381.3),
		("EIO", 14.2, 259.0, 297.1, 494.5, _FULL, 12, 1, 457.1, 127.9), ("GKIO", 297.1, 519.0, 555.7, 494.5, _FULL, 10, 1, 457.1, 381.3),
	],
	"reg_exams_2": [
		("ICO", 14.2, 259.1, 297.1, 132.0, _SHORT, 10, 1, 94.7, 128.0), ("IDO", 297.1, 519.1, 557.2, 132.0, _SHORT, 10, 1, 94.7, 390.3),
		("NESO", 14.2, 259.1, 297.1, 374.9, _SHORT, 10, 1, 337.5, 128.0), ("NSSO", 297.1, 519.1, 557.2, 374.9, _SHORT, 10, 1, 337.5, 390.3),
		("NHO", 14.2, 259.1, 297.1, 617.7, _SHORT, 10, 1, 580.4, 128.0), ("NLRO", 297.1, 519.1, 557.2, 617.7, _SHORT, 10, 1, 580.4, 390.3),
	],
	"reg_payment": [("CIO", 14.2, 259.0, 297.2, 77.3, 14.95, 2, 11, 40.0, 128.0)],
}
TICK_STEP = 53.85          # from one tick box to the next
# Rows of the table that hold the total: below the last printed row, also where class 11 and 12 are blank.
TOTAL_TOP = {"ISO": 391.6, "IMO": 391.6, "EIO": 733.0, "GKIO": 733.0, "CIO": 107.2}
# (day, month) printed beside the tick boxes, in their order: slot A, B and C.
PRINTED_DATES = {
	"ISO": ((9, 10), (2, 12), (18, 12)), "IMO": ((8, 10), (1, 12), (17, 12)), "EIO": ((5, 10), (26, 11), (16, 12)),
	"GKIO": ((28, 9), (18, 11), (15, 12)), "ICO": ((29, 9), (19, 11), (5, 1)), "IDO": ((7, 10), (30, 11), (11, 1)),
	"NESO": ((6, 10), (27, 11), (8, 1)), "NSSO": ((6, 10), (27, 11), (8, 1)), "NHO": ((1, 10), (25, 11), (7, 1)),
	"NLRO": ((30, 9), (20, 11), (6, 1)), "CIO": ((9, 12), (12, 1)),
}
PRINTED_FEE = 150


def subject_classes(subject: str) -> list[str]:
	block = next(block for blocks in BLOCKS.values() for block in blocks if block[0] == subject)
	return [str(block[7] + i) for i in range(block[6])]


@lru_cache(maxsize=1)
def student_boxes() -> dict:
	"""{page type: [{(subject, class): (x0, y0, x1, y1)}, ...]}, one table per subject."""
	return {
		page: [
			{(subject, str(first + i)): (x0, top + i * height, x1, top + (i + 1) * height) for i in range(rows)}
			for subject, _left, x0, x1, top, height, rows, first, _tick_top, _tick_left in blocks
		]
		for page, blocks in BLOCKS.items()
	}


def find_pages(image: bytes) -> list[dict]:
	"""The pages of the form on one scanned image, in the order of the form: page type, straightened image
	(JPEG) and, for a page with students, "boxes": the state of every box as in book_form_reader, "ticks":
	{subject: [position of each ticked exam date]}, cut(subject) for one table enlarged and totals([subject])
	for only the written totals. The totals are covered on the image: an AI that sees them makes the numbers fit."""
	scan = cv2.imdecode(np.frombuffer(image, np.uint8), cv2.IMREAD_COLOR)
	if scan is None:
		return []
	points, descriptors = base._features(scan)
	if len(points) < 50:
		return []
	matches = []
	for page_type, (printed, printed_descriptors) in _templates().items():
		placed = base._place(printed, printed_descriptors, points, descriptors)
		if placed and (placed[0] >= base.MIN_FOUND or _read_students(base._straighten(scan, placed[1]), page_type)):
			matches.append((*placed, page_type))
	found = []
	for score, transform, page_type in sorted(matches, key=lambda match: -match[0]):
		corners = _corners(transform)
		if not any(base._overlap(corners, _corners(other[1])) > 0.25 for other in found):
			found.append((page_type, transform, score))
	found += _other_halves(found, points, descriptors, scan.shape)

	pages = []
	for page_type, transform, score in found:
		straight = base._straighten(scan, transform)
		corners = _corners(transform)
		page = {
			"page_type": page_type, "score": round(score, 2), "boxes": _read_students(straight, page_type), "ticks": {},
			"dpi": round(72 * np.linalg.norm(corners[1] - corners[0]) / PAGE[0]),
		}
		if page["boxes"]:
			page["ticks"] = _read_ticks(straight, page_type)
			page["cut"] = partial(_cut_table, scan, transform, page_type)
			page["totals"] = partial(_list_totals, scan, transform, page_type)
			for block in BLOCKS[page_type]:
				x0, y0, x1, y1 = _total_area(block)
				straight[round(y0 * SCALE):round(y1 * SCALE), round(x0 * SCALE):round(x1 * SCALE)] = 255
		else:
			straight = base._straighten(scan, transform, (-8, -MARGIN, PAGE[0] + 8, PAGE[1] + MARGIN))
		page["image"] = base._jpeg(straight)
		pages.append(page)
	order = ("reg_details", "reg_exams_1", "reg_exams_2", "reg_payment")
	return sorted(pages, key=lambda page: order.index(page["page_type"]))


def _corners(transform):
	return base._project(np.array([(0, 0), (PAGE[0], 0), PAGE, (0, PAGE[1])]), transform)


def _other_halves(found, points, descriptors, shape) -> list[tuple]:
	"""The other half of an A3 sheet when only one half was recognised, so that no students are lost."""
	added, types = [], {page_type for page_type, _transform, _score in found}
	height, width = shape[:2]
	image_area = np.array([(0, 0), (width, 0), (width, height), (0, height)], np.float32)
	for page_type, transform, _score in found:
		index, right = PAGES[page_type]
		partner = next(name for name, place in PAGES.items() if place == (index, 1 - right))
		if partner in types:
			continue
		moved = transform @ np.array([[1, 0, -PAGE[0] if right else PAGE[0]], [0, 1, 0], [0, 0, 1.0]])
		if not base._is_page(moved) or base._overlap(_corners(moved), image_area) < 0.8:
			continue  # that half was not scanned
		printed, printed_descriptors = _templates()[partner]
		placed = base._refine(moved, printed, printed_descriptors @ descriptors.T, points)
		added.append((partner, placed[1], placed[0]) if placed else (partner, moved, 0))
	return added


def _read_students(straight, page_type) -> dict | None:
	tables = student_boxes().get(page_type)
	return base._read_boxes(straight, tables) if tables else None


def _read_ticks(straight, page_type) -> dict:
	"""Positions of the ticked exam dates per subject; more than one is for a person to decide."""
	depth, ticks = base._ink_depth(straight), {}
	for table, block in zip(student_boxes()[page_type], BLOCKS[page_type], strict=True):
		down, right = base._line_shift(depth, table) or (0, 0)
		subject, top, left = block[0], block[8] + down, block[9] + right
		amounts = []
		for position in range(len(PRINTED_DATES[subject])):
			amounts.append(_ink_in_square(depth, left + position * TICK_STEP, top))
		ticks[subject] = [position for position, amount in enumerate(amounts) if amount > TICKED]
	return ticks


def _ink_in_square(depth, left, top) -> float:
	"""Square points of ink inside a tick box. The printed square itself is looked for around its place."""
	side, thick = round(TICK_SIDE * SCALE), 3
	x0, y0 = (max(0, round((start - TICK_REACH) * SCALE)) for start in (left, top))
	reach = side + round(2 * TICK_REACH * SCALE)
	area = (depth[y0:y0 + reach, x0:x0 + reach] > base.INK).astype(np.float32)
	if min(area.shape) < side + thick:
		return 0
	# The weakest of the four sides counts: a thick tick mark can look like one side, not like all four.
	found = None
	for line in (np.s_[:thick, :], np.s_[-thick:, :], np.s_[:, :thick], np.s_[:, -thick:]):
		one_side = np.zeros((side + thick, side + thick), np.float32)
		one_side[line] = 1
		match = cv2.matchTemplate(area, one_side, cv2.TM_CCORR)
		found = match if found is None else np.minimum(found, match)
	y, x = np.unravel_index(found.argmax(), found.shape)
	inset = round(1.8 * SCALE)
	return float(area[y + inset:y + side - inset + thick, x + inset:x + side - inset + thick].sum()) / SCALE**2


def _total_area(block) -> tuple:
	"""The line Total no of students, from its first letter to the end of the space for the number."""
	subject, left, _x0, x1, top, height, rows, *_rest = block
	y0 = TOTAL_TOP.get(subject, top + rows * height)
	right = left > 100
	tall = height == _FULL  # on these pages the line is higher and, on the right, runs under the classes
	return left + (1.5 if right else 33), y0 + 1, x1 + (23 if right and tall else -1), y0 + (18.5 if tall else 14.5)


def _cut_table(scan, transform, page_type, subject) -> bytes:
	"""One subject with its heading, tick boxes and rows, without the total, larger than on the page."""
	_subject, left, _x0, x1, top, height, rows, *_rest = next(block for block in BLOCKS[page_type] if block[0] == subject)
	# The right-hand subjects have their classes on the right.
	area = (left - 2, top - 58, x1 + (26 if left > 100 else 2), top + rows * height + 1)
	return base._jpeg(base._straighten(scan, transform, area, CUT_SCALE))


def _list_totals(scan, transform, page_type, subjects) -> bytes:
	"""The lines Total no of students of the given subjects below each other, with the code beside each."""
	rows = []
	for block in BLOCKS[page_type]:
		if block[0] in subjects:
			x0, y0, x1, y1 = _total_area(block)
			strip = base._straighten(scan, transform, (x0, y0 - 2, x1, y1 + 5), CUT_SCALE)
			row = np.full((strip.shape[0] + 16, 240 + strip.shape[1], 3), 255, np.uint8)
			cv2.putText(row, block[0], (12, row.shape[0] // 2 + 12), cv2.FONT_HERSHEY_SIMPLEX, 1.2, (0, 0, 0), 3, cv2.LINE_AA)
			row[8:8 + strip.shape[0], 220:220 + strip.shape[1]] = strip
			row[-2:] = 0
			rows.append(row)
	width = max(row.shape[1] for row in rows)
	return base._jpeg(np.vstack([cv2.copyMakeBorder(row, 0, 0, 0, width - row.shape[1], cv2.BORDER_CONSTANT, value=(255, 255, 255)) for row in rows]))


@lru_cache(maxsize=1)
def _templates() -> dict:
	with np.load(TEMPLATE_FILE) as stored:
		return {
			page_type: (stored[f"{page_type}_points"].astype(np.float32), base._normalise(stored[f"{page_type}_features"]))
			for page_type in PAGES
		}


def build_templates(form_pdf: str) -> None:
	"""Store the print features of the blank form. Only features are kept, no image of the form."""
	import fitz

	stored, zoom = {}, 2.0
	with fitz.open(form_pdf) as pdf:
		for page_type, (page_index, right_half) in PAGES.items():
			clip = fitz.Rect(right_half * PAGE[0], 0, (right_half + 1) * PAGE[0], PAGE[1])
			pixmap = pdf[page_index].get_pixmap(matrix=fitz.Matrix(zoom, zoom), clip=clip, colorspace=fitz.csGRAY, alpha=False)
			grey = np.frombuffer(pixmap.samples, np.uint8).reshape(pixmap.height, pixmap.width)
			keypoints, descriptors = cv2.SIFT_create(nfeatures=base.TEMPLATE_FEATURES).detectAndCompute(grey, None)
			stored[f"{page_type}_points"] = np.array([keypoint.pt for keypoint in keypoints], np.float32) / zoom
			stored[f"{page_type}_features"] = descriptors.astype(np.uint8)
	np.savez_compressed(TEMPLATE_FILE, **stored)
