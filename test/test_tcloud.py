import asyncio
import json
from unittest.mock import Mock

import pytest
from aiohttp import ClientResponseError

import crawlers.tcloud as tcloud

# noinspection PyProtectedMember
from crawlers.tcloud import (
	_DEFAULT_SSTRING,
	TCloudDownloader,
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


class _FakeResponse:
	def __init__(self, payload):
		self._payload = payload
		self.headers = {}

	async def json(self, content_type=None):
		return self._payload

	async def read(self):
		return json.dumps(self._payload).encode()

	async def __aenter__(self):
		return self

	async def __aexit__(self, *exc_info):
		return False


def _gateway_error(status: int, message: str) -> ClientResponseError:
	return ClientResponseError(Mock(url=Mock()), (), status=status, message=message)


class _FakeClient:
	"""按顺序返回预置响应，并记录每次 POST 的表单。"""

	def __init__(self, payloads):
		self._payloads = list(payloads)
		self.forms = []

	def post(self, url, data=None, headers=None):
		self.forms.append(dict(data))
		return _FakeResponse(self._payloads.pop(0))


class _FlakyClient(_FakeClient):
	"""预置项可以是异常，抛出后再返回后续响应，用于测试重试。"""

	def __init__(self, payloads):
		super().__init__(payloads)
		self.calls = 0

	def post(self, url, data=None, headers=None):
		self.calls += 1
		self.forms.append(dict(data))
		payload = self._payloads.pop(0)
		if isinstance(payload, Exception):
			raise payload
		return _FakeResponse(payload)


_EXPIRED = {"code": 1, "message": "线上直接调阅有效期已结束"}
_OK = {"sessionID": "abc123", "info": []}


def test_expired_share_falls_back_to_bare_identifier():
	"""分享参数过期被拒后，应改用 HospCode=0000 + 本地 sign 的最小表单重试。"""
	url = (
		"https://pacs.6thhosp.com:7347/tcloud/TCloudViewer.html"
		"?studyUIDs=abc%3D%3D&hospcode=AF%2BmnM&SubSysCode=42502652100&sign=deadbeef"
	)
	client = _FakeClient([_EXPIRED, _OK])
	downloader = TCloudDownloader(client, url)
	downloader.sstring = _decode_js_base64(_DEFAULT_SSTRING)

	body = asyncio.run(downloader._request_study_info())

	assert body == _OK
	assert len(client.forms) == 2
	first, fallback = client.forms
	assert first["HospCode"] == "AF+mnM"
	assert first["sign"] == "deadbeef"
	assert first["SubSysCode"] == "42502652100"
	assert fallback["HospCode"] == "0000"
	assert "SubSysCode" not in fallback
	assert fallback["sign"] == _md5_field(downloader.sstring, fallback["StudyUID"])


def test_expired_share_without_share_params_raises():
	"""第一次请求已是最小表单时不重试，直接抛出服务器消息。"""
	url = "https://pacs.6thhosp.com:7347/tcloud/TCloudViewer.html?studyUIDs=abc%3D%3D"
	client = _FakeClient([_EXPIRED])
	downloader = TCloudDownloader(client, url)
	downloader.sstring = _decode_js_base64(_DEFAULT_SSTRING)

	with pytest.raises(Exception, match="线上直接调阅有效期已结束"):
		asyncio.run(downloader._request_study_info())
	assert len(client.forms) == 1


async def _no_sleep(_seconds):
	return None


def test_gateway_502_is_retried(monkeypatch):
	"""医院网关偶发 502，单次抖动不应中断下载。"""
	monkeypatch.setattr(tcloud.asyncio, "sleep", _no_sleep)
	client = _FlakyClient([_gateway_error(502, "Bad Gateway"), _OK])
	downloader = TCloudDownloader(client, "https://pacs.6thhosp.com:7347/tcloud/TCloudViewer.html?studyUIDs=abc%3D%3D")

	body = asyncio.run(downloader._post_study_info({"StudyUID": "abc"}))

	assert body == _OK
	assert client.calls == 2


def test_client_error_is_not_retried(monkeypatch):
	monkeypatch.setattr(tcloud.asyncio, "sleep", _no_sleep)
	client = _FlakyClient([_gateway_error(404, "Not Found")])
	downloader = TCloudDownloader(client, "https://pacs.6thhosp.com:7347/tcloud/TCloudViewer.html?studyUIDs=abc%3D%3D")

	with pytest.raises(ClientResponseError):
		asyncio.run(downloader._post_study_info({"StudyUID": "abc"}))
	assert client.calls == 1
