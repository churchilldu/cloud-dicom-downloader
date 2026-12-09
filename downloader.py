import asyncio
import sys

from yarl import URL

from crawlers import szjudianyun, hinacom, cq12320, shdc, zscloud, ftimage, mtywcloud, yzhcloud, sugh, jdyfy, tcloud, rjyy


async def main():
	address = URL(sys.argv[1])
	host = address.host

	if host.endswith(".medicalimagecloud.com"):
		module_ = hinacom
	elif host == "mdmis.cq12320.cn":
		module_ = cq12320
	elif host == "qr.szjudianyun.com":
		module_ = szjudianyun
	elif host == "ylyyx.shdc.org.cn":
		module_ = shdc
	elif host == "zscloud.zs-hospital.sh.cn":
		module_ = zscloud
	elif host == "app.ftimage.cn" or host == "yyx.ftimage.cn":
		module_ = ftimage
	elif host == "m.yzhcloud.com":
		module_ = yzhcloud
	elif host == "ss.mtywcloud.com":
		module_ = mtywcloud
	elif host == "work.sugh.net":
		module_ = sugh
	elif host == "cloudpacs.jdyfy.com":
		module_ = jdyfy
	elif "/tcloud/TCloudViewer.html" in address.path:
		# 海纳医信 TCloud 查看器，各家医院域名不同，按路径匹配。
		module_ = tcloud
	elif host.endswith(".rjh.com.cn") or "/webImageRJZYV2/" in address.path:
		# 瑞金医院医联体的分享页与查看器，同属一个域名体系。
		module_ = rjyy
	else:
		return print("不支持的网站，详情见 README.md")

	await module_.run(*sys.argv[1:])


if __name__ == "__main__":
	asyncio.run(main())
