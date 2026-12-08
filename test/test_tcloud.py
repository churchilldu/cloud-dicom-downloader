import pytest

# noinspection PyProtectedMember
from crawlers.tcloud import (
	_DEFAULT_SSTRING,
	_decode_js_base64,
	_md5_field,
	_normalize_age,
	_parse_viewer_query,
	_pick_pixel_layout,
	_safe_uid,
)


def test_parse_viewer_query_keeps_plus():
	url = (
		"https://pacs.6thhosp.com:7347/tcloud/TCloudViewer.html"
		"?studyUIDs=abc==,def==&hospcode=AF+mnMPlNzX+5Gi9A5aFlw==&SubSysCode=42502652100&sign=ff"
	)
	params = _parse_viewer_query(url)
	assert params["hospcode"] == "AF+mnMPlNzX+5Gi9A5aFlw=="
	assert params["studyUIDs"] == "abc==,def=="
	assert params["SubSysCode"] == "42502652100"


def test_parse_viewer_query_without_query():
	assert _parse_viewer_query("https://example.com/tcloud/TCloudViewer.html") == {}


def test_default_sstring():
	assert _decode_js_base64(_DEFAULT_SSTRING) == "WinningHealthTechnologyGroupCo.,Ltd."


def test_md5_field_uses_first_32_chars_of_sstring():
	assert _md5_field(_decode_js_base64(_DEFAULT_SSTRING), "startDownload") == "0a35d900a11e147bacefe46c0e1b69f8"


def test_normalize_age():
	assert _normalize_age("25Y") == "025Y"
	assert _normalize_age(" 3M ") == "003M"
	assert _normalize_age("") == ""
	assert _normalize_age("unknown") == ""


@pytest.mark.parametrize("value, expected", [
	("1.2.840.113564.10001.2026092614291492710.1012160", True),
	("", False),
	("1.2.840", True),
	("1.2.840.abc", False),
])
def test_safe_uid(value, expected):
	uid = _safe_uid(value)
	assert (uid == value) is expected
	assert len(uid) <= 64


def test_pick_pixel_layout_16_bit():
	pixels = bytes(range(256)) * 8
	data, bits = _pick_pixel_layout(pixels, 32, 32)
	assert bits == 16
	assert data == pixels[:32 * 32 * 2]


def test_pick_pixel_layout_8_bit():
	pixels = bytes(range(256)) * 4
	data, bits = _pick_pixel_layout(pixels, 32, 32)
	assert bits == 8
	assert data == pixels


def test_pick_pixel_layout_rejects_short_data():
	with pytest.raises(Exception):
		_pick_pixel_layout(b"\0" * 100, 32, 32)
