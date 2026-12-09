"""
瑞金医院医联体（rjh.com.cn）分享链接爬虫。

支持两种链接：

- 分享页：`.../web/fore-end/index.html#/check-detail-share?shareId=...&xeguId=...&unitId=...`
- 查看器：`.../webImageRJZYV2/activeImage.html?...&xeguid=...&token=...&sUrl=wss://...`

分享页会先用 shareId 换出影像访问地址和一个有效期约 10 分钟的 token，查看器再连
WebSocket 网关取图。查看器界面只提供按屏幕缩放的 JPEG，而返回原始 DICOM 的
GetImageFile 命令在网关上并未实现（服务器恒返回 execute failed），因此这里改用
GetImageBinary 的 level=2 请求原始像素（ZIP 压缩的 8/16 位裸数据），再按
GetImageInfo 返回的标签封装成 DICOM。
"""

import json
import struct
import zipfile
from io import BytesIO
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import parse_qsl, urlsplit

import websockets
from pydicom.uid import generate_uid
from tqdm import tqdm
from yarl import URL

from crawlers._utils import SeriesDirectory, new_http_client, suggest_save_dir
from crawlers.tcloud import _clean, _float_or_none, _int_or_none, _multi_value, _write_dicom

# 分享页把网关地址加密写在 serverConfig.yml 里，这里直接写死该部署的前置机网关。
_GATEWAY = "https://rjmc-pacsview-intf.rjh.com.cn:4430/gw"

# 查看器连接 WebSocket 时使用的用户名，取自分享页源码里的固定值。
_WS_USER_NAME = "xx"

_sex_map = {"男": "M", "女": "F"}
_age_unit_map = {"岁": "Y", "月": "M", "周": "W", "日": "D"}


def _suffix_of(filename: str, data: bytes) -> str:
	"""GetImageFile 返回的原始文件可能是 DICOM、PDF 等，优先用文件名后缀，其次看魔数。"""
	suffix = Path(filename).suffix.lower()
	if suffix:
		return suffix
	if data[:2] == b"\xff\xd8":
		return ".jpg"
	if data[:4] == b"\x89PNG":
		return ".png"
	if data[128:132] == b"DICM":
		return ".dcm"
	if data[:5] == b"%PDF-":
		return ".pdf"
	return ".bin"


def _le_int(data: bytes, offset: int) -> int:
	return struct.unpack("<I", data[offset : offset + 4])[0]


def _query_of(url: str) -> dict[str, str]:
	"""
	分享页的参数挂在 hash 路由里（#/check-detail-share?...），查看器的在普通查询串里，
	两处都解析一遍，谁有用谁。
	"""
	parts = urlsplit(url)
	query = parts.query
	if not query and "?" in parts.fragment:
		query = parts.fragment.split("?", 1)[1]
	return dict(parse_qsl(query, keep_blank_values=True))


def _unwrap_frame(rest: bytes) -> bytes:
	"""
	二进制响应在 JSON 之后还有两段 4 字节小端长度（整包长度、数据长度），
	对应 c.js 里 subarray(4+i+4) 之后取 JPEG 或 appendFullData 的跳法。
	"""
	if len(rest) < 8:
		return b""
	return rest[8:]


def _unzip_pixels(payload: bytes, rows: int, columns: int, samples: int, bits_allocated: int) -> bytes:
	"""level=2 的响应是 ZIP，里面名为 "1" 的条目就是裸像素。"""
	expected = rows * columns * samples * bits_allocated // 8
	with zipfile.ZipFile(BytesIO(payload)) as pack:
		pixels = pack.read("1")
	if len(pixels) < expected:
		raise Exception(f"像素数据不完整：{rows}×{columns} 需要 {expected} 字节，实际 {len(pixels)} 字节")
	return pixels[:expected]


def _parse_pixel_info(value: Any) -> tuple[int, int, int, int, int]:
	"""GetImageInfo 的 pixelInfo 形如 1\\16\\15\\14\\0。"""
	numbers = [_int_or_none(part) or 0 for part in _multi_value(value)]
	while len(numbers) < 5:
		numbers.append(0)
	samples, bits_allocated, bits_stored, high_bit, pixel_representation = numbers[:5]
	return samples or 1, bits_allocated or 8, bits_stored or 8, high_bit, pixel_representation


def _modality_of(series: dict, info: dict) -> str:
	"""
	网关把拍片序列标成 RF，但 SPOT 静态图按 DICOM 习惯归为 DX，查看器里两者显示一致。
	"""
	modality = _clean(series.get("modality") or info.get("modality")).upper()
	if "SPOT" in _clean(info.get("imageType")).upper() or modality == "RF":
		return "DX"
	return modality or "DX"


def _study_datetime(value: Any) -> tuple[str, str]:
	study_time = _clean(value)
	if len(study_time) >= 14:
		return study_time[:8], study_time[8:14]
	return "", study_time


class _Access(NamedTuple):
	xeguid: str
	token: str
	ws_url: str
	origin: str
	sex: str
	accession_no: str


class _WebSocketSession:
	"""
	对应 c.js 的 CXeMessageProcesser：文本帧发 JSON；响应可能是纯文本 JSON，
	也可能是 [4 字节长度][JSON][二进制负载] 的内嵌格式。
	"""

	def __init__(self, ws_url: str, token: str, origin: str):
		self.ws_url = ws_url
		self.token = token
		self.origin = origin
		self.session_id = ""
		self.msg_count = 0
		self.ws = None

	async def connect(self):
		self.ws = await websockets.connect(
			self.ws_url,
			additional_headers={"Origin": self.origin},
			ping_interval=None,
			max_size=64 * 1024 * 1024,
		)
		await self._send(
			{
				"head": {
					"cmdName": "CreateSession",
					"msgID": self._next_id(),
					"uData": "",
					"token": self.token,
					"sessionID": "",
				},
				"body": {"userName": _WS_USER_NAME},
			}
		)
		response, _ = await self._receive()
		head = response.get("head", {})
		if head.get("errCode"):
			raise Exception(f"创建会话失败：{head.get('errText') or head}")
		self.session_id = _clean(response.get("body", {}).get("sessionID"))

	def _next_id(self) -> int:
		self.msg_count += 1
		return self.msg_count

	async def _send(self, message: dict):
		await self.ws.send(json.dumps(message, ensure_ascii=False))

	async def _receive(self) -> tuple[dict, bytes]:
		data = await self.ws.recv()
		if isinstance(data, str):
			return json.loads(data), b""
		data = bytes(data)
		json_length = _le_int(data, 0)
		header = json.loads(data[4 : 4 + json_length].decode("utf-8", "replace"))
		return header, data[4 + json_length :]

	async def call(self, cmd: str, body: dict) -> tuple[dict, bytes]:
		message = {
			"head": {"cmdName": cmd, "msgID": self._next_id(), "uData": "", "token": self.token},
			"body": dict(body, sessionID=self.session_id),
		}
		await self._send(message)
		response, rest = await self._receive()
		head = response.get("head", {})
		if head.get("errCode"):
			raise Exception(f"{cmd} 失败：{head.get('errText') or head}")
		return response, rest

	async def close(self):
		if self.ws is None:
			return
		try:
			await self._send(
				{"head": {"cmdName": "CloseSession", "msgID": self._next_id(), "uData": "", "sessionID": self.session_id}}
			)
			await self.ws.wait_closed()
		except Exception:
			pass


class RJYYDownloader:
	def __init__(self, share_url: str):
		self.share_url = share_url
		self.params = _query_of(share_url)

	async def download(self):
		access = await self._resolve_access()
		session = _WebSocketSession(access.ws_url, access.token, access.origin)
		await session.connect()
		try:
			await self._download_study(session, access)
		finally:
			await session.close()

	async def _resolve_access(self) -> _Access:
		"""分享链接换 token，查看器链接直接取参；token 有效期很短，统一重新申请。"""
		share_id = self.params.get("shareId")
		xeguid = _clean(self.params.get("xeguid") or self.params.get("xeguId"))
		share_data: dict = {}

		if share_id:
			async with new_http_client() as client:
				share_data = await self._request_share_details(client, share_id)
			xeguid = _clean(share_data.get("xeguid")) or xeguid

		if not xeguid:
			raise Exception("链接中缺少检查标识（xeguid / shareId），无法下载")

		token = ""
		try:
			async with new_http_client() as client:
				token = await self._request_token(client, xeguid)
		except Exception as error:
			print(f"申请影像 token 失败，改用链接中的 token：{error}")
			token = _clean(self.params.get("token"))
		if not token:
			raise Exception("无法获取影像 token，链接可能已失效")

		ws_url = _clean(self.params.get("sUrl") or share_data.get("imageSocketUrl"))
		if not ws_url:
			raise Exception("链接中缺少影像服务地址（sUrl / imageSocketUrl）")

		page_url = _clean(share_data.get("imageUrl")) or self.share_url
		origin = str(URL(page_url).origin) if URL(page_url).origin else str(URL(self.share_url).origin)

		return _Access(
			xeguid=xeguid,
			token=token,
			ws_url=ws_url,
			origin=origin,
			sex=_sex_map.get(_clean(share_data.get("sex")), ""),
			accession_no=_clean(share_data.get("outId")),
		)

	async def _request_share_details(self, client, share_id: str) -> dict:
		async with client.post(f"{_GATEWAY}/share/v1/Share/getShareUrl", json={"data": {"id": share_id}}) as response:
			payload = await response.json(content_type=None)
		if payload.get("subCode") != "SUCCESS":
			raise Exception(payload.get("subMsg") or "获取分享信息失败，链接可能已过期")
		data = payload.get("data") or {}

		async with client.post(_clean(data.get("url")), json=json.loads(_clean(data.get("param")) or "{}")) as response:
			payload = await response.json(content_type=None)
		if payload.get("subCode") != "SUCCESS":
			raise Exception(payload.get("subMsg") or "获取检查信息失败，链接可能已过期")
		return payload.get("data") or {}

	async def _request_token(self, client, xeguid: str) -> str:
		async with client.get(f"{_GATEWAY}/user/token/getToken?data={xeguid}") as response:
			payload = await response.json(content_type=None)
		if payload.get("subCode") != "SUCCESS":
			raise Exception(payload.get("subMsg") or "获取影像 token 失败")
		return _clean((payload.get("data") or {}).get("token"))

	async def _download_study(self, session: _WebSocketSession, access: _Access):
		response, _ = await session.call("GetStudyInfo", {"xeGUID": access.xeguid, "hidePatientInfo": False})
		study = response.get("body", {})
		response, _ = await session.call("GetSeriesInfo", {"xeGUID": access.xeguid})
		series_list = [s for s in (response.get("body", {}).get("series") or []) if _int_or_none(s.get("imageTotal"))]

		if not series_list:
			raise Exception("服务器没有返回影像数据")

		patient = _clean(study.get("patientName")) or "未知患者"
		kind = _clean(study.get("studydescribe")) or _clean(study.get("modality")) or "检查"
		study_date, study_time = _study_datetime(study.get("studyTime"))
		study_dir = suggest_save_dir(patient, kind, study.get("studyTime") or "未知时间")
		print(f"下载 {patient} 的 {kind} 到：{study_dir}", flush=True)

		patient_age = _clean(study.get("patientAge"))
		if patient_age:
			patient_age = f"{patient_age}{_age_unit_map.get(_clean(study.get('patientAgeUnit')), 'Y')}"

		total = sum(_int_or_none(s.get("imageTotal")) or 0 for s in series_list)
		progress = tqdm(total=total, unit="张")
		try:
			for series in series_list:
				await self._download_series(session, access, study, series, study_dir, patient, patient_age, study_date, study_time, progress)
		finally:
			progress.close()

	async def _download_series(
		self,
		session: _WebSocketSession,
		access: _Access,
		study: dict,
		series: dict,
		study_dir,
		patient: str,
		patient_age: str,
		study_date: str,
		study_time: str,
		progress: tqdm,
	):
		series_index = series.get("index")
		series_number = _int_or_none(series.get("seriesNumber"))
		series_desc = _clean(series.get("seriesDesc"))
		series_uid = _clean(series.get("seriesUID"))
		image_total = _int_or_none(series.get("imageTotal")) or 0
		dir_ = SeriesDirectory(study_dir, series_number, series_desc, max(image_total, 1))

		for index in range(image_total):
			response, _ = await session.call(
				"GetImageInfo",
				{"xeGUID": access.xeguid, "seriesIndex": series_index, "currentImageIndexs": [index], "reservedImageIndexs": None, "hidePatientInfo": False},
			)
			info = response.get("body", {}).get("dicomInfo") or {}
			rows = _int_or_none(info.get("width"))
			columns = _int_or_none(info.get("height"))
			if not rows or not columns:
				raise Exception(f"序列 {series_desc} 第 {index + 1} 张缺少尺寸信息，无法下载")
			samples, bits_allocated, bits_stored, _, pixel_representation = _parse_pixel_info(info.get("pixelInfo"))
			frame_count = max(_int_or_none(info.get("numOfFrames")) or 1, 1)

			for frame in range(frame_count):
				kind, payload, suffix = await self._request_image(session, access.xeguid, series_index, index, frame)
				if kind == "pixels":
					pixels = _unzip_pixels(payload, rows, columns, samples, bits_allocated)
					path = dir_.get(index * frame_count + frame, "dcm")
					_write_dicom(
						path,
						study_uid=_clean(info.get("studyInstanceUID")) or generate_uid(),
						series_uid=series_uid or generate_uid(),
						instance_uid=generate_uid(),
						instance_number=index * frame_count + frame + 1,
						rows=rows,
						columns=columns,
						pixel_data=pixels,
						meta={
							"Modality": _modality_of(series, info),
							"BitsStored": bits_stored,
							"PixelRepresentation": pixel_representation,
							"PhotometricInterpretation": _clean(info.get("photoMetricInterpretation")) or "MONOCHROME2",
							"PatName": patient,
							"PatID": access.xeguid,
							"PatSex": access.sex,
							"PatAge": patient_age,
							"StudyDate": study_date,
							"StudyTime": study_time,
							"StudyDesc": _clean(study.get("studydescribe")),
							"StudyNo": _clean(study.get("studyid")),
							"AccessNo": access.accession_no,
							"SeriesNumber": series_number,
							"ImageType": info.get("imageType"),
							"pixelSpacing": info.get("pixelSpacing"),
							"RescaleSlope": _float_or_none(info.get("fSlope")),
							"RescaleIntercept": _float_or_none(info.get("fIntercept")),
						},
						image={"SeriesDesc": series_desc},
					)
				else:
					# 服务器不给原始像素时退而求其次保存原始文件或 JPEG，至少不丢图。
					ext = "jpg" if kind == "jpg" else (suffix[1:] if suffix else "bin")
					path = dir_.get(index * frame_count + frame, ext)
					path.write_bytes(payload)
					if ext != "dcm":
						print(f"警告：影像 {index + 1} 没有原始像素，已保存为 {path.name}")
				progress.update(1)

	async def _request_image(self, session: _WebSocketSession, xeguid: str, series_index, index: int, frame: int) -> tuple[str, bytes, str]:
		"""
		返回 (种类, 负载, 后缀)：pixels 是 ZIP 压缩的裸像素、需要封装；jpg 是 JPEG；
		file 是服务器上的原始文件（DICOM、PDF 报告等）。依次尝试原始像素、GetImageFile、JPEG，
		因为不同部署实现不同：主院没有 GetImageFile，睡眠监测中心这类部署则没有原始像素。
		"""
		try:
			response, rest = await session.call(
				"GetImageBinary",
				{"xeGUID": xeguid, "seriesIndex": series_index, "currentImages": [{"index": index, "frameIndex": frame, "level": "2", "tileIndexes": []}], "reservedImages": None},
			)
			body = response.get("body", {})
			if body.get("tileIndex", -1) >= 0:
				raise Exception("服务器按分块返回影像，当前版本不支持")
			data = _unwrap_frame(rest)
			if data[:2] == b"PK":
				return "pixels", data, ""
		except Exception as error:
			if "分块" in str(error):
				raise

		try:
			response, rest = await session.call(
				"GetImageFile",
				{"xeGUID": xeguid, "seriesIndex": series_index, "index": index, "frameIndex": frame, "highPriority": True},
			)
			data = _unwrap_frame(rest)
			if data:
				return "file", data, _suffix_of(_clean(response.get("body", {}).get("filename")), data)
		except Exception:
			pass

		response, rest = await session.call(
			"GetImageBinary",
			{"xeGUID": xeguid, "seriesIndex": series_index, "currentImages": [{"index": index, "frameIndex": frame, "level": "1", "tileIndexes": []}], "reservedImages": None},
		)
		return "jpg", _unwrap_frame(rest), ""


async def run(share_url: str, *args):
	await RJYYDownloader(share_url).download()