"""Read cell values from a binary Excel workbook (.xlsb), which openpyxl cannot open.

Only what the bulk import needs: sheet names and cell values (numbers, texts, booleans). Formulas give
their last saved result; formats, dates (they stay serial numbers) and everything else are ignored.
Record layouts are from Microsoft's MS-XLSB specification.
"""

import io
import re
import struct
import zipfile

# Record types
ROW, SHEET, SST_ITEM = 0, 156, 19
RK, ERROR, BOOL, REAL, TEXT, SHARED_TEXT = 2, 3, 4, 5, 6, 7
FORMULA_TEXT, FORMULA_REAL, FORMULA_BOOL, FORMULA_ERROR = 8, 9, 10, 11


def _records(data):
	"""(type, payload) of each record. Type and size are stored 7 bits per byte."""
	at, end = 0, len(data)
	while at < end:
		kind = data[at]
		at += 1
		if kind & 0x80:
			kind = (kind & 0x7F) | ((data[at] & 0x7F) << 7)
			at += 1
		size = 0
		for shift in (0, 7, 14, 21):
			byte = data[at]
			at += 1
			size |= (byte & 0x7F) << shift
			if not byte & 0x80:
				break
		yield kind, data[at : at + size]
		at += size


def _string(data, at):
	"""(text, position after it)."""
	length = struct.unpack_from("<I", data, at)[0]
	if length == 0xFFFFFFFF:
		return "", at + 4
	end = at + 4 + 2 * length
	return data[at + 4 : end].decode("utf-16le"), end


def _rk(raw):
	"""A number packed in 30 bits: an integer or the top of a float, maybe times 100."""
	if raw & 2:
		number = struct.unpack("<i", struct.pack("<I", raw))[0] >> 2
	else:
		number = struct.unpack("<d", struct.pack("<Q", (raw & 0xFFFFFFFC) << 32))[0]
	return number / 100 if raw & 1 else number


class XlsbWorkbook:
	def __init__(self, content: bytes):
		self.zip = zipfile.ZipFile(io.BytesIO(content))
		self.shared = []
		if "xl/sharedStrings.bin" in self.zip.namelist():
			self.shared = [_string(d, 1)[0] for k, d in _records(self.zip.read("xl/sharedStrings.bin")) if k == SST_ITEM]
		targets = {}
		for tag in re.findall(r"<Relationship\s[^>]+>", self.zip.read("xl/_rels/workbook.bin.rels").decode()):
			targets[re.search(r'\bId="([^"]+)"', tag)[1]] = re.search(r'\bTarget="([^"]+)"', tag)[1]
		self.sheets = {}  # name -> part, in workbook order
		for kind, data in _records(self.zip.read("xl/workbook.bin")):
			if kind == SHEET:
				rel_id, at = _string(data, 8)
				target = targets.get(rel_id, "")
				self.sheets[_string(data, at)[0]] = target.lstrip("/") if target.startswith("/") else f"xl/{target}"

	def rows(self, name: str) -> list[list]:
		"""Every row of a sheet from row 1, blank rows included, so list positions match Excel."""
		found, row = {}, 0
		for kind, data in _records(self.zip.read(self.sheets[name])):
			if kind == ROW:
				row = struct.unpack_from("<I", data)[0]
			elif RK <= kind <= FORMULA_ERROR:
				value = self._value(kind, data)
				if value not in (None, ""):
					found.setdefault(row, {})[struct.unpack_from("<I", data)[0]] = value
		out = []
		for i in range(max(found, default=-1) + 1):
			cells = found.get(i, {})
			out.append([cells.get(c) for c in range(max(cells, default=-1) + 1)])
		return out

	def _value(self, kind, data):
		if kind == RK:
			return _rk(struct.unpack_from("<I", data, 8)[0])
		if kind in (REAL, FORMULA_REAL):
			return struct.unpack_from("<d", data, 8)[0]
		if kind == SHARED_TEXT:
			return self.shared[struct.unpack_from("<I", data, 8)[0]]
		if kind in (TEXT, FORMULA_TEXT):
			return _string(data, 8)[0]
		if kind in (BOOL, FORMULA_BOOL):
			return bool(data[8])
		return None  # #N/A, #REF! ...
