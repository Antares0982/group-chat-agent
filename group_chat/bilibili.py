"""Bilibili video references carried by QQ text and mini-app cards."""

import html
import json
import re
from urllib.parse import parse_qs, urlsplit


def video_url(source: str) -> str:
    source = source.strip()
    bvid = r"BV[0-9A-Za-z]{10}"
    if re.fullmatch(bvid, source):
        return f"https://www.bilibili.com/video/{source}/"
    url = urlsplit(source)
    if url.scheme in {"https", "http"}:
        page = parse_qs(url.query).get("p", ["1"])[0]
        suffix = (
            f"?p={int(page)}"
            if re.fullmatch(r"[0-9]{1,8}", page) and int(page) > 1
            else ""
        )
        if url.netloc.lower() in {"bilibili.com", "www.bilibili.com", "m.bilibili.com"}:
            match = re.fullmatch(rf"/video/({bvid})/?", url.path)
            if match:
                return f"https://www.bilibili.com/video/{match[1]}/{suffix}"
        if url.netloc.lower() == "b23.tv" and re.fullmatch(
            r"/[A-Za-z0-9]+/?", url.path
        ):
            return f"https://b23.tv{url.path.rstrip('/')}{suffix}"
    raise ValueError("请提供 BV 号、B 站视频链接或 b23.tv 短链")


def card_text(raw) -> str | None:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            try:
                raw = json.loads(html.unescape(raw))
            except ValueError:
                return None
    meta = raw.get("meta") if isinstance(raw, dict) else None
    detail = meta.get("detail_1") if isinstance(meta, dict) else None
    if not isinstance(detail, dict):
        return None
    link = detail.get("qqdocurl") or detail.get("jumpUrl")
    if not isinstance(link, str):
        return None
    try:
        url = video_url(link)
    except ValueError:
        return None
    title = detail.get("desc") or detail.get("title")
    return (
        f"{title.strip()}\n{url}" if isinstance(title, str) and title.strip() else url
    )
