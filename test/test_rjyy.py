import asyncio
import json
import struct
import zipfile
from io import BytesIO

import pytest

# noinspection PyProtectedMember
from crawlers.rjyy import (
	RJYYDownloader,
	_modality_of,
	_parse_pixel_info,
	_query_of,
	_study_datetime,
	_unwrap_frame,
	_unzip_pixels,
)


def test_query_of_share_url_reads_hash_route():
	url = "https://lk-pacsview.rjh.com.cn/web/fore-end/index.html#/check-detail-share?shareId=1327&xeguId=P0240503300998&unitId=rjby"
	params = _query_of(url)
	assert params["shareId"] == "1327"
	assert params["xeguId"] == "P0240503300998"
	assert params["unitId"] == "rjby"


def test_query_of_viewer_url():
	url = "https://lk-pacsview.rjh.com.cn/webImageRJZYV2/activeImage.html?&xeguid=P1&token=abc&sUrl=wss://ydyx.rjh.com.cn:8083/image"
	params = _query_of(url)
	assert params["xeguid"] == "P1"
	assert params["sUrl"] == "wss://ydyx.rjh.com.cn:8083/image"


def test_unwrap_frame_skips_two_length_prefixes():
	rest = struct.pack("<II", 10, 6) + b"payload"
	assert _unwrap_frame(rest) == b"payload"
	assert _unwrap_frame(b"short") == b""


def test_unzip_pixels_reads_entry_named_one():
	buffer = BytesIO()
	with zipfile.ZipFile(buffer, "w") as pack:
		pack.writestr("1", bytes(range(256)) * 4)
	assert len(_unzip_pixels(buffer.getvalue(), 16, 16, 1, 8)) == 256


def test_unzip_pixels_rejects_short_payload():
	buffer = BytesIO()
	with zipfile.ZipFile(buffer, "w") as pack:
		pack.writestr("1", b"\0\0")
	with pytest.raises(Exception, match="像素数据不完整"):
		_unzip_pixels(buffer.getvalue(), 16, 16, 1, 8)


def test_parse_pixel_info():
	assert _parse_pixel_info("1\\16\\15\\14\\0") == (1, 16, 15, 14, 0)
	assert _parse_pixel_info("") == (1, 8, 8, 0, 0)


def test_modality_of_maps_spot_plates_to_dx():
	assert _modality_of({"modality": "RF"}, {"imageType": "DERIVED\\SECONDARY\\SINGLE PLANE\\SPOT_P"}) == "DX"
	assert _modality_of({"modality": "CT"}, {"imageType": ""}) == "CT"


def test_study_datetime():
	assert _study_datetime("20240503103123") == ("20240503", "103123")
	assert _study_datetime("") == ("", "")


class _FakeSession:
	"""按顺序返回预置响应（或抛出预置异常），并记录每次调用。"""

	def __init__(self, responses):
		self._responses = list(responses)
		self.calls = []

	async def call(self, cmd, body):
		self.calls.append((cmd, body))
		response = self._responses.pop(0)
		if isinstance(response, Exception):
			raise response
		return response


def _binary_frame(payload: bytes, level: int, body_extra: dict | None = None) -> tuple[dict, bytes]:
	body = {"level": level, "index": 0, "frameIndex": 0, "seriesIndex": 0, "xeGUID": "x"}
	body.update(body_extra or {})
	header = {"head": {"cmdName": "GetImageBinaryRsp", "errCode": 0}, "body": body}
	rest = struct.pack("<II", len(payload) + 4, len(payload)) + payload
	return header, rest


def test_request_image_prefers_original_zip():
	payload = b"PK\x03\x04" + b"\0" * 10
	session = _FakeSession([_binary_frame(payload, 2)])
	kind, data, suffix = asyncio.run(RJYYDownloader("https://x/")._request_image(session, "x", 0, 0, 0))
	assert (kind, data, suffix) == ("pixels", payload, "")
	assert len(session.calls) == 1
	assert session.calls[0][1]["currentImages"][0]["level"] == "2"


def test_request_image_uses_get_image_file_after_format_error():
	dicom = b"\0" * 128 + b"DICM" + b"\0" * 10
	session = _FakeSession([Exception("msg format error"), _binary_frame(dicom, 2, {"filename": "a.dcm"})])
	kind, data, suffix = asyncio.run(RJYYDownloader("https://x/")._request_image(session, "x", 0, 0, 0))
	assert (kind, data, suffix) == ("file", dicom, ".dcm")
	assert session.calls[1][0] == "GetImageFile"


def test_request_image_keeps_pdf_report_from_get_image_file():
	"""睡眠监测中心这类部署没有原始像素，GetImageFile 直接返回 PDF 报告。"""
	pdf = b"%PDF-1.4" + b"\0" * 10
	session = _FakeSession([Exception("No Image Found!"), _binary_frame(pdf, 2, {"filename": "x.pdf"})])
	kind, data, suffix = asyncio.run(RJYYDownloader("https://x/")._request_image(session, "x", 0, 0, 0))
	assert (kind, data, suffix) == ("file", pdf, ".pdf")


def test_request_image_falls_back_when_server_sends_jpg():
	jpg = b"\xff\xd8" + b"\0" * 10
	session = _FakeSession([_binary_frame(jpg, 2), Exception("execute failed!"), _binary_frame(jpg, 1)])
	kind, data, suffix = asyncio.run(RJYYDownloader("https://x/")._request_image(session, "x", 0, 0, 0))
	assert (kind, data, suffix) == ("jpg", jpg, "")
	assert len(session.calls) == 3
	assert session.calls[2][1]["currentImages"][0]["level"] == "1"