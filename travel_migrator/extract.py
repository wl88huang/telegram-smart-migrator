import http.client
import io
import re
import ssl
import zipfile
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from .classify import MAP_HOSTS, SHORT_HOSTS

MAX_ANALYSIS_BYTES = 20 * 1024 * 1024
MAX_TEXT = 12000


def expand_short(url):
    for _ in range(5):
        parts = urlsplit(url)
        if (parts.scheme != "https" or parts.netloc.lower() not in MAP_HOSTS or
                len(url) > 4096 or re.search(r"[\x00-\x20\\]", url)):
            return None
        if parts.hostname not in SHORT_HOSTS:
            return url
        if parts.hostname == "goo.gl" and not parts.path.startswith("/maps"):
            return None
        conn = http.client.HTTPSConnection(parts.hostname, timeout=5, context=ssl.create_default_context())
        try:
            path = parts.path or "/"
            if parts.query:
                path += "?" + parts.query
            conn.request("HEAD", path, headers={"User-Agent": "TelegramTravelMigrator/1.0"})
            response = conn.getresponse()
            location = response.getheader("Location")
            if response.status not in {301, 302, 303, 307, 308} or not location:
                return None
            url = urljoin(url, location)
        finally:
            conn.close()
    return None


OCR_LANGUAGES = {
    "繁體中文": ["ch_tra", "en"], "簡體中文": ["ch_sim", "en"], "日文": ["ja", "en"],
    "韓文": ["ko", "en"], "英文": ["en"],
}


class OCR:
    def __init__(self, language, device, models, progress=lambda *_: None):
        self.language, self.device = language, device
        self.languages = tuple(OCR_LANGUAGES) if language == "自動多語" else (language,)
        self.models = str(models)
        self.user_network = str(Path(models) / "user-network")
        self.readers = {}
        self.reader = None
        self.gpu = False
        self.progress = progress
        self.cache_version = f"easyocr-1.7.2/tiles-v1/{language}"

    @property
    def actual_device(self):
        return "CUDA" if self.gpu else "CPU"

    def load(self):
        import easyocr
        for index, language in enumerate(self.languages, 1):
            if language in self.readers:
                continue
            self.progress(f"OCR 模型 {index}/{len(self.languages)}：{language}，讀取或下載中")
            reader = easyocr.Reader(
                OCR_LANGUAGES[language], gpu=self.gpu, model_storage_directory=self.models,
                user_network_directory=self.user_network, verbose=False, detector=self.reader is None,
            )
            if self.reader is None:
                self.reader = reader
            else:
                reader.detector = self.reader.detector
            self.readers[language] = reader
            self.progress(f"OCR 模型 {index}/{len(self.languages)}：{language}，已就緒（{self.actual_device}）")

    def read(self, images):
        import torch
        if not self.readers:
            self.gpu = self.device == "CUDA" and torch.cuda.is_available()
        try:
            return self.read_all(images)
        except (RuntimeError, OSError):
            if not self.gpu:
                raise
            self.gpu = False
            self.reader = None
            self.readers.clear()
            self.progress("CUDA OCR 無法執行，切換至 CPU")
            return self.read_all(images)

    def read_all(self, images):
        import numpy as np
        from PIL import Image
        self.load()
        if isinstance(images, np.ndarray):
            images = (Image.fromarray(images),)
        output, seen = [], set()
        for image in images:
            zones = np.asarray(image.convert("RGB"))
            horizontal, free = self.reader.detect(zones)
            gray = np.asarray(image.convert("L"))
            choices = {}
            for reader in self.readers.values():
                found = reader.recognize(gray, horizontal[0], free[0], detail=1)
                for position, text, confidence in found:
                    box = tuple(round(float(axis)) for point in position for axis in point)
                    if box not in choices or choices[box][1] < confidence:
                        choices[box] = (text, confidence)
            for text, _ in choices.values():
                text = text.strip()
                key = " ".join(text.casefold().split())
                if text and key not in seen:
                    output.append(text)
                    seen.add(key)
        return "\n".join(output)[:MAX_TEXT]


def image_tiles(image):
    from PIL import ImageOps
    upright = ImageOps.exif_transpose(image)
    width, height = upright.size
    preview = upright.copy()
    preview.thumbnail((1800, 1800))
    yield preview
    if max(width, height) <= 1800:
        return
    tile = 1450
    xcount = min(4, max(1, (width + 1199) // 1200))
    ycount = min(4, max(1, (height + 1199) // 1200))
    for yi in range(ycount):
        top = yi * max(0, height - tile) // max(1, ycount - 1)
        for xi in range(xcount):
            left = xi * max(0, width - tile) // max(1, xcount - 1)
            yield upright.crop((left, top, min(width, left + tile), min(height, top + tile)))


def photo_evidence(data, ocr):
    from PIL import Image
    result = {}
    with Image.open(io.BytesIO(data)) as image:
        gps = image.getexif().get_ifd(34853)
        if all(key in gps for key in (1, 2, 3, 4)):
            def degrees(values):
                d, m, s = map(float, values)
                return d + m / 60 + s / 3600
            try:
                lat, lon = degrees(gps[2]), degrees(gps[4])
                result["座標"] = [(lat * (-1 if gps[1] == "S" else 1), lon * (-1 if gps[3] == "W" else 1))]
            except (ValueError, TypeError, ZeroDivisionError):
                result["擷取狀態"] = "EXIF 座標無法解析"
        if ocr:
            try:
                if image.width * image.height > 25_000_000:
                    raise ValueError("image too large")
                result["OCR"] = ocr.read(tuple(image_tiles(image)))
            except Exception as exc:
                result["擷取狀態"] = f"OCR 未完成（{type(exc).__name__}）"
    return result


def office_text(data):
    from defusedxml.ElementTree import fromstring
    values = []
    limit = 0
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for item in archive.infolist():
            if not re.fullmatch(
                r"word/(document|header\d+|footer\d+)\.xml|xl/(sharedStrings|worksheets/sheet\d+)\.xml",
                item.filename,
            ):
                continue
            if item.file_size + limit > 8 * 1024 * 1024:
                continue
            limit += item.file_size
            root = fromstring(archive.read(item))
            values.extend(node.text for node in root.iter() if node.tag.rsplit("}", 1)[-1] == "t" and node.text)
    return "\n".join(values)[:MAX_TEXT]


def attachment_evidence(data, media, ocr=None):
    mime = media.get("mime", "")
    name = media.get("name", "").lower()
    if media.get("kind") == "photo" or mime.startswith("image/"):
        return photo_evidence(data, ocr)
    if mime == "application/pdf" or name.endswith(".pdf"):
        from pypdf import PdfReader
        doc = PdfReader(io.BytesIO(data))
        text = []
        for page in doc.pages[:25]:
            text.append(page.extract_text() or "")
            if sum(map(len, text)) >= MAX_TEXT:
                break
        return {"PDF": "\n".join(text)[:MAX_TEXT]}
    if name.endswith((".docx", ".xlsx")):
        return {"文件": office_text(data)}
    return {}
