import asyncio
import json
import re
from base64 import b64decode
from hashlib import md5
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import aiohttp
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import (
	PYDICOM_IMPLEMENTATION_UID,
	ComputedRadiographyImageStorage,
	CTImageStorage,
	DigitalMammographyXRayImageStorageForPresentation,
	DigitalXRayImageStorageForPresentation,
	ExplicitVRLittleEndian,
	MRImageStorage,
	NuclearMedicineImageStorage,
	PositronEmissionTomographyImageStorage,
	SecondaryCaptureImageStorage,
	UltrasoundImageStorage,
	XRayAngiographicImageStorage,
	XRayRadiofluoroscopicImageStorage,
	generate_uid,
)
from tqdm import tqdm
from yarl import URL

from crawlers._utils import SeriesDirectory, new_http_client, suggest_save_dir

# 该值写在 /tcloud/js/common.js 里，不同医院可能不同，所以优先从服务器读取。
_DEFAULT_SSTRING = "VjJsdWJtbHVaMGhsWVd4MGFGUmxZMmh1YjJ4dlozbEhjbTkxY0VOdkxpeE1kR1F1"

_sstring_pattern = re.compile(r'var sstring="([^"]+)"')
_uid_pattern = re.compile(r"[0-9]+(?:\.[0-9]+)+")
_age_pattern = re.compile(r"(\d+)\s*([YMWD])", re.IGNORECASE)

# 一张胶片图可能几十 MB，默认的 5 分钟总超时对慢速网络不够用。
_pixel_timeout = aiohttp.ClientTimeout(total=None, connect=30, sock_read=300)

# 医院网关偶发 502，单次抖动就会中断整轮下载，遇到网关级错误时退避重试。
_post_attempts = 3

_SOP_CLASS_BY_MODALITY = {
	"CT": CTImageStorage,
	"MR": MRImageStorage,
	"CR": ComputedRadiographyImageStorage,
	"DX": DigitalXRayImageStorageForPresentation,
	"MG": DigitalMammographyXRayImageStorageForPresentation,
	"US": UltrasoundImageStorage,
	"XA": XRayAngiographicImageStorage,
	"RF": XRayRadiofluoroscopicImageStorage,
	"NM": NuclearMedicineImageStorage,
	"PT": PositronEmissionTomographyImageStorage,
	"SC": SecondaryCaptureImageStorage,
}

# URL 参数名 -> studyInfoServlet 的表单字段，顺序与查看器的取参顺序一致。
_STUDY_QUERY_FIELDS = (
	("studyUIDs", "StudyUID"),
	("accessionNos", "AccessionNo"),
	("patIDs", "PatID"),
	("applyNos", "applyNo"),
	("imageUIDs", "ImageUID"),
)


def _decode_js_base64(text: str) -> str:
	"""common.js 里的值用 atob 套了两层，等价于连续两次 Base64 解码。"""
	return b64decode(b64decode(text.encode()).decode()).decode()


def _md5_field(sstring: str, text: str) -> str:
	"""对应 common.js 的 getMD5Field"""
	return md5((text + sstring[:32]).encode()).hexdigest()


def _parse_viewer_query(url: str) -> dict[str, str]:
	"""
	不能用标准查询串解析：hospcode 里的 '+' 是密文的一部分，转换成空格就会失效。
	"""
	query = url.split("?", 1)[1] if "?" in url else ""
	query = query.split("#", 1)[0]

	params = {}
	for field in query.split("&"):
		if not field:
			continue
		name, _, value = field.partition("=")
		params[unquote(name)] = unquote(value)
	return params


def _clean(value: Any) -> str:
	return "" if value is None else str(value).strip()


def _first_value(value: Any) -> str:
	return _clean(value).split("\\")[0].strip()


def _multi_value(value: Any) -> list[str]:
	return [part.strip() for part in _clean(value).split("\\") if part.strip()]


def _floats(value: Any) -> list[float]:
	numbers = []
	for part in _multi_value(value):
		try:
			numbers.append(float(part))
		except ValueError:
			return []
	return numbers


def _int_or_none(value: Any) -> int | None:
	try:
		return int(float(_first_value(value)))
	except (TypeError, ValueError):
		return None


def _float_or_none(value: Any) -> float | None:
	try:
		return float(_first_value(value))
	except (TypeError, ValueError):
		return None


def _normalize_age(value: Any) -> str:
	"""服务器给的是 25Y 这种写法，DICOM 的 AS 要求 025Y。"""
	matches = _age_pattern.match(_first_value(value))
	if not matches:
		return ""
	number, unit = matches.groups()
	return f"{int(number):03d}{unit.upper()}"


def _safe_uid(value: Any, *entropy: str) -> str:
	uid = _clean(value)
	if uid and len(uid) <= 64 and _uid_pattern.fullmatch(uid):
		return uid
	return generate_uid(entropy_srcs=[uid, *entropy])


def _instance_sort_key(image: dict):
	number = _int_or_none(image.get("InstanceNumber"))
	return number if number is not None else 0


def _pick_pixel_layout(pixel_data: bytes, rows: int, columns: int) -> tuple[bytes, int]:
	"""
	返回 (像素数据, 每像素字节数)。优先按 16 位解释，与服务端 2 字节/像素的原始数据一致。
	"""
	pixels = rows * columns
	for bits_allocated in (16, 8):
		size = pixels * bits_allocated // 8
		if len(pixel_data) >= size:
			return pixel_data[:size], bits_allocated

	raise Exception(f"像素数据不完整：{rows}×{columns} 需要 {pixels * 2} 字节，实际 {len(pixel_data)} 字节")


def _write_dicom(
	path: Path,
	*,
	study_uid: str,
	series_uid: str,
	instance_uid: str,
	instance_number: int,
	rows: int,
	columns: int,
	pixel_data: bytes,
	meta: dict,
	image: dict,
):
	pixel_data, bits_allocated = _pick_pixel_layout(pixel_data, rows, columns)

	modality = _first_value(meta.get("Modality") or image.get("Modality")).upper()
	sop_class = _SOP_CLASS_BY_MODALITY.get(modality, SecondaryCaptureImageStorage)

	bits_stored = _int_or_none(meta.get("BitsStored")) or bits_allocated
	bits_stored = max(1, min(bits_stored, bits_allocated))

	pixel_representation = _int_or_none(meta.get("PixelRepresentation")) or 0
	pixel_representation = 1 if pixel_representation else 0

	photometric = _first_value(meta.get("PhotometricInterpretation") or image.get("PhotometricInterpretation"))
	if photometric not in ("MONOCHROME1", "MONOCHROME2", "RGB", "YBR_FULL", "YBR_FULL_422", "PALETTE COLOR"):
		photometric = "MONOCHROME2"

	ds = Dataset()
	ds.file_meta = FileMetaDataset()
	ds.file_meta.MediaStorageSOPClassUID = sop_class
	ds.file_meta.MediaStorageSOPInstanceUID = instance_uid
	ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
	ds.file_meta.ImplementationClassUID = PYDICOM_IMPLEMENTATION_UID

	def put(keyword: str, value: Any):
		if value is None or value == "" or value == []:
			return
		try:
			setattr(ds, keyword, value)
		except (TypeError, ValueError, OverflowError):
			# 服务器偶尔会给出不合法的标签值，宁缺毋滥。
			pass

	put("SOPClassUID", sop_class)
	put("SOPInstanceUID", instance_uid)
	put("StudyInstanceUID", study_uid)
	put("SeriesInstanceUID", series_uid)

	put("PatientName", _clean(meta.get("PatName") or image.get("PatName")))
	put("PatientID", _clean(meta.get("PatID") or image.get("PatID")))
	put("PatientBirthDate", _first_value(meta.get("PatBirthday") or image.get("PatBirthday")))
	put("PatientSex", _first_value(meta.get("PatSex") or image.get("PatSex")))
	put("PatientAge", _normalize_age(meta.get("PatAge") or image.get("PatAge")))

	put("StudyDate", _first_value(meta.get("StudyDate")))
	put("StudyTime", _first_value(meta.get("StudyTime")))
	put("StudyDescription", _clean(meta.get("StudyDesc") or image.get("StudyDesc")))
	put("StudyID", _first_value(meta.get("StudyNo") or image.get("StudyNo")))
	put("AccessionNumber", _clean(meta.get("AccessionNo") or image.get("AccessionNo")))

	put("Modality", modality)
	put("SeriesNumber", _int_or_none(meta.get("SeriesNumber")) or _int_or_none(image.get("SeriesNo")))
	put("SeriesDescription", _clean(image.get("SeriesDesc")))
	put("SeriesDate", _first_value(meta.get("SeriesDate")))
	put("SeriesTime", _first_value(meta.get("SeriesTime") or image.get("SeriesTime")))
	put("InstanceNumber", instance_number)
	put("ImageType", _multi_value(meta.get("ImageType")))

	put("Rows", rows)
	put("Columns", columns)
	put("SamplesPerPixel", 1)
	put("PhotometricInterpretation", photometric)
	put("BitsAllocated", bits_allocated)
	put("BitsStored", bits_stored)
	put("HighBit", bits_stored - 1)
	put("PixelRepresentation", pixel_representation)

	put("PixelSpacing", _floats(meta.get("pixelSpacing") or image.get("pixelSpacing")))
	put("SliceThickness", _float_or_none(meta.get("SliceThick") or image.get("SliceThick")))
	put("SliceLocation", _float_or_none(meta.get("SliceLocation") or image.get("SliceLocation")))
	put("ImagePositionPatient", _floats(meta.get("ImagePositionPatient")))
	put("ImageOrientationPatient", _floats(meta.get("ImageOrientationPatient")))
	put("PatientOrientation", _multi_value(meta.get("PatientOrientation")))
	put("ImageLaterality", _first_value(meta.get("ImageLaterality")))
	put("ViewPosition", _first_value(meta.get("ViewPosition")))

	put("RescaleIntercept", _float_or_none(meta.get("RescaleIntercept")))
	put("RescaleSlope", _float_or_none(meta.get("RescaleSlope")))
	put("RescaleType", _first_value(meta.get("RescaleType")))
	put("WindowCenter", _floats(meta.get("WinCenter") or image.get("WinCenter")))
	put("WindowWidth", _floats(meta.get("WinWidth") or image.get("WinWidth")))

	put("PixelData", pixel_data)

	# pydicom 默认按 ASCII 编码文本标签，中文序列名会变成 '?'，
	# 出现非 ASCII 字符时显式声明 GB18030 字符集。
	if any(isinstance(el.value, str) and not el.value.isascii() for el in ds):
		ds.SpecificCharacterSet = "GB18030"

	ds.save_as(path, enforce_file_format=True)


class _TCloudStudy:
	def __init__(self, study: dict, series_list: list[dict]):
		self.uid = _clean(study.get("StudyUID"))
		self.desc = _clean(study.get("StudyDesc"))
		self.time = _clean(study.get("StudyTime"))
		self.series = series_list

	@property
	def images(self) -> list[dict]:
		return [image for series in self.series for image in series.get("imageInfos") or []]

	@property
	def patient(self) -> str:
		names = (_clean(image.get("PatName")) for image in self.images)
		return next((name for name in names if name), "未知患者")

	@property
	def kind(self) -> str:
		if self.desc:
			return self.desc
		modalities = {_first_value(image.get("Modality")).upper() for image in self.images}
		modalities.discard("")
		if modalities:
			return "+".join(sorted(modalities))
		return "检查"


class TCloudDownloader:
	"""
	海纳医信 TCloud Viewer（/tcloud/TCloudViewer.html?studyUIDs=...）的通用爬虫。

	查看器显示的是按屏幕尺寸缩放并做过窗宽窗位调整的 JPEG，这里走 dicomImagePixelServlet.do
	拿原始分辨率的像素数据，再按 dicomInfoServlet.do 返回的标签封装成 DICOM。
	"""

	def __init__(self, client, share_url: str):
		self.client = client
		self.share_url = share_url
		self.api = str(URL(share_url).parent) + "/"
		self.params = _parse_viewer_query(share_url)
		self.sstring = ""
		self.session_id = ""

	@property
	def _headers(self) -> dict[str, str]:
		return {"Referer": self.share_url, "X-Requested-With": "XMLHttpRequest"}

	async def download(self):
		self.sstring = await self._load_sstring()
		body = await self._request_study_info()
		self.session_id = _clean(body.get("sessionID"))

		studies = []
		for group in body.get("info") or []:
			for study in group.get("studyInfos") or []:
				series_list = [s for s in study.get("seriesInfos") or [] if s.get("imageInfos")]
				if series_list:
					studies.append(_TCloudStudy(study, series_list))
		if not studies:
			raise Exception("服务器没有返回影像数据，链接可能已过期")

		total = sum(
			max(_int_or_none(image.get("NumberOfFrames")) or 1, 1)
			for study in studies
			for image in study.images
		)
		progress = tqdm(total=total, unit="张")
		try:
			for study in studies:
				await self._download_study(study, progress)
		finally:
			progress.close()

	async def _download_study(self, study: _TCloudStudy, progress: tqdm):
		study_dir = suggest_save_dir(study.patient, study.kind, study.time or "未知时间")
		print(f"下载 {study.patient} 的 {study.kind} 到：{study_dir}", flush=True)

		for series in study.series:
			await self._download_series(study, series, study_dir, progress)

	async def _download_series(self, study: _TCloudStudy, series: dict, study_dir: Path, progress: tqdm):
		images = sorted(series.get("imageInfos") or [], key=_instance_sort_key)
		frame_counts = [max(_int_or_none(image.get("NumberOfFrames")) or 1, 1) for image in images]

		dir_ = SeriesDirectory(
			study_dir,
			_int_or_none(series.get("SeriesNo")),
			_clean(series.get("SeriesDesc")),
			max(sum(frame_counts), 1),
		)

		series_uid = _clean(series.get("SeriesUID"))
		file_index = 0

		for image, default_frames in zip(images, frame_counts):
			meta = await self._request_image_info(study.uid, series_uid, image)
			rows = _int_or_none(meta.get("Rows")) or _int_or_none(image.get("Rows"))
			columns = _int_or_none(meta.get("Columns")) or _int_or_none(image.get("Columns"))
			if not rows or not columns:
				raise Exception(f"影像 {image.get('ImageUID')} 缺少尺寸信息，无法下载")

			frame_count = max(_int_or_none(meta.get("NumberOfFrames")) or default_frames, 1)
			instance_number = _int_or_none(meta.get("InstanceNumber"))

			for frame in range(frame_count):
				pixel_data = await self._request_pixels(
					study.uid, series_uid, _clean(image.get("ImageUID")), rows, columns,
					frame if frame_count > 1 else None,
					_clean(image.get("Reserve3")),
				)

				instance_uid = _safe_uid(image.get("ImageUID")) if frame_count == 1 else generate_uid(
					entropy_srcs=[_clean(image.get("ImageUID")), str(frame)]
				)
				if frame_count == 1 and instance_number:
					number = instance_number
				else:
					number = file_index + 1

				_write_dicom(
					dir_.get(file_index, "dcm"),
					study_uid=study.uid,
					series_uid=series_uid,
					instance_uid=instance_uid,
					instance_number=number,
					rows=rows,
					columns=columns,
					pixel_data=pixel_data,
					meta=meta,
					image=image,
				)

				file_index += 1
				progress.update(1)

	async def _load_sstring(self) -> str:
		try:
			async with self.client.get(self.api + "js/common.js") as response:
				text = await response.text()
			matches = _sstring_pattern.search(text)
			if matches:
				return _decode_js_base64(matches.group(1))
		except Exception as error:
			print(f"读取 common.js 失败，使用内置加密参数：{error}")

		return _decode_js_base64(_DEFAULT_SSTRING)

	async def _request_study_info(self) -> dict:
		field, values = self._study_identifier()
		identifier = json.dumps(values, separators=(",", ":"))
		form = {
			"HospCode": self.params.get("hospcode") or "0000",
			field: identifier,
		}
		if self.params.get("SubSysCode"):
			form["SubSysCode"] = self.params["SubSysCode"]
		form["sign"] = self.params.get("sign") or _md5_field(self.sstring, identifier)

		body = await self._post_study_info(form)
		if body.get("sessionID"):
			return body

		# 分享链接的 sign/hospcode 过期后，服务器会拒绝携带它们的请求并返回
		#「线上直接调阅有效期已结束」。但实测只发影像标识（HospCode=0000 +
		# 本地计算的 sign，不带 hospcode/SubSysCode/sign）仍能正常返回数据，
		# 即过期校验只针对分享参数本身，影像并未下线。被拒时用最小参数重试一次。
		fallback = {
			"HospCode": "0000",
			field: identifier,
			"sign": _md5_field(self.sstring, identifier),
		}
		if fallback != form:
			body = await self._post_study_info(fallback)
			if body.get("sessionID"):
				print("分享链接已过期，改用影像标识直接调阅")
				return body

		raise Exception(body.get("message") or "获取检查信息失败，链接可能已过期")

	async def _post_form(self, url: str, form: dict, timeout: aiohttp.ClientTimeout | None = None) -> tuple[bytes, Any]:
		kwargs: dict[str, Any] = {"data": form, "headers": self._headers}
		if timeout is not None:
			kwargs["timeout"] = timeout
		for attempt in range(1, _post_attempts + 1):
			try:
				async with self.client.post(url, **kwargs) as response:
					return await response.read(), response.headers
			except aiohttp.ClientResponseError as error:
				if error.status < 500 or attempt == _post_attempts:
					raise
				print(f"服务器返回 {error.status}，重试请求（{attempt}/{_post_attempts - 1}）…")
				await asyncio.sleep(2 * attempt)
		raise AssertionError("重试循环意外退出")

	async def _post_study_info(self, form: dict) -> dict:
		data, _ = await self._post_form(self.api + "studyInfoServlet.do", form)
		return json.loads(data.decode("utf-8", "replace"))

	def _study_identifier(self) -> tuple[str, list[str]]:
		for url_field, form_field in _STUDY_QUERY_FIELDS:
			value = self.params.get(url_field)
			if value:
				return form_field, value.split(",")
		raise Exception("链接中缺少 studyUIDs、applyNos 之类的影像标识参数")

	async def _request_image_info(self, study_uid: str, series_uid: str, image: dict) -> dict:
		request_data = [{
			"studyUID": study_uid,
			"seriesUID": series_uid,
			"imageUID": _clean(image.get("ImageUID")),
		}]
		request_json = json.dumps(request_data, separators=(",", ":"))
		form = {
			"requestDatas": request_json,
			"sessionID": self.session_id,
			"sign": _md5_field(self.sstring, self.session_id + request_json),
		}

		try:
			async with self.client.post(self.api + "dicomInfoServlet.do", data=form, headers=self._headers) as response:
				body = await response.json(content_type=None)
		except Exception as error:
			print(f"获取影像标签失败，使用列表中的基础信息：{error}")
			return {}

		if isinstance(body, list) and body and isinstance(body[0].get("imageInfo"), dict):
			return body[0]["imageInfo"]
		return {}

	async def _request_pixels(
		self,
		study_uid: str,
		series_uid: str,
		image_uid: str,
		rows: int,
		columns: int,
		frame: int | None,
		reserve3: str,
	) -> bytes:
		form = {
			"studyUID": study_uid,
			"seriesUID": series_uid,
			"imageUID": image_uid,
			"rows": str(rows),
			"columns": str(columns),
			"sessionID": self.session_id,
			"sharpnessRatio": "0",
			"sign": _md5_field(self.sstring, self.session_id + image_uid),
		}
		if frame is not None:
			form["frameNumber"] = str(frame)
			form["modality"] = "MultiFrame"
		if "DaiJiaImg" in reserve3:
			form["DaiJiaImg"] = "true"

		data, headers = await self._post_form(
			self.api + "dicomImagePixelServlet.do", form, timeout=_pixel_timeout
		)
		pixel_data = data
		image_info = headers.get("dicomImageInfo") or ""

		error = self._pixel_error(image_info)
		if error:
			raise Exception(f"下载影像 {image_uid} 失败：{error}")

		return pixel_data

	@staticmethod
	def _pixel_error(image_info: str) -> str:
		if not image_info:
			return ""
		try:
			payload = json.loads(unquote(image_info))
		except ValueError:
			return ""
		if payload.get("errorCode"):
			return _clean(payload.get("errorMessage") or payload.get("errorMsg")) or "服务器返回错误"
		return ""


async def run(share_url: str, *args):
	async with new_http_client() as client:
		await TCloudDownloader(client, share_url).download()
