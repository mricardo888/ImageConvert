"""
ImageConvert - A Python library for converting between different image formats

Author: Ricardo (https://github.com/mricardo888)

Supported formats:
- JPEG (.jpg, .jpeg, .jfif)
- PNG (.png)
- BMP (.bmp)
- TIFF (.tiff, .tif)
- WebP (.webp)
- RAW (.raw) [optional: imageconvert[raw]]
- HEIF/HEIC (.heif, .heic)
- AVIF (.avif)
- PDF (.pdf) [pure-Python streaming writer; pypdfium2 reader/renderer]

Features:
- Preserves EXIF, ICC color profiles, DPI, and other metadata during conversion
- Maintains file creation and modification timestamps
- Supports bounded-memory streaming batch processing and directory recursion
- Extracts metadata including EXIF, camera info, GPS, and PDF metadata
- PDF support for both reading and writing images without intermediate disk files

Usage examples:

    from imageconvert import ImageConvert
"""

from __future__ import annotations

import ctypes
import io
import math
import os
import tempfile
import threading
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from fractions import Fraction
from pathlib import Path
from typing import Any, Callable, Dict, Generator, Iterable, List, Optional, Set, Tuple, Union

from PIL import ExifTags, Image, ImageOps, features

if ".jfif" not in Image.registered_extensions():
    try:
        Image.register_extension("JPEG", ".jfif")
    except Exception:
        pass

_PDFIUM_LOCK = threading.Lock()
_INIT_LOCK = threading.Lock()
_heif_registered: Optional[bool] = None
_avif_registered: Optional[bool] = None

_EXT_TO_FORMAT: Dict[str, str] = {
    ".jpg": "JPEG",
    ".jpeg": "JPEG",
    ".jfif": "JPEG",
    ".png": "PNG",
    ".bmp": "BMP",
    ".tiff": "TIFF",
    ".tif": "TIFF",
    ".webp": "WEBP",
    ".avif": "AVIF",
    ".heif": "HEIF",
    ".heic": "HEIF",
}

_PAGE_SIZES: Dict[str, Tuple[int, int]] = {
    "a4": (595, 842),
    "letter": (612, 792),
    "legal": (612, 1008),
    "a3": (842, 1191),
    "a5": (420, 595),
}

_PDF_INFO_KEYS: Tuple[Tuple[str, str], ...] = (
    ("title", "Title"),
    ("author", "Author"),
    ("subject", "Subject"),
    ("keywords", "Keywords"),
    ("creator", "Creator"),
    ("producer", "Producer"),
)

_RASTER_EXTENSIONS = frozenset(_EXT_TO_FORMAT.keys())
_JPEG_EXTENSIONS = frozenset({".jpg", ".jpeg", ".jfif"})
_HEIF_EXTENSIONS = frozenset({".heif", ".heic"})
_METADATA_EXCLUDE_KEYS = frozenset({
    "exif",
    "exif_bytes",
    "file_timestamps",
    "raw_metadata",
    "pdf_info",
    "icc_profile",
    "dpi",
})
_STRIP_INFO_KEYS = ("exif", "icc_profile", "xmp", "XML:com.adobe.xmp", "photoshop")
_EXIF_POINTER_TAGS = frozenset({
    ExifTags.IFD.Exif,
    ExifTags.IFD.GPSInfo,
    ExifTags.IFD.Interop,
})
_CAMERA_MARKER_TAGS = frozenset({
    ExifTags.Base.Make,
    ExifTags.Base.Model,
    ExifTags.Base.Artist,
    ExifTags.Base.DocumentName,
    ExifTags.Base.Copyright,
    ExifTags.Base.DateTime,
})
_DPI_SUPPORTED_EXTENSIONS = frozenset({".jpg", ".jpeg", ".jfif", ".png", ".tiff", ".tif"})
_ICC_SUPPORTED_EXTENSIONS = frozenset({
    ".jpg", ".jpeg", ".jfif", ".png", ".webp", ".tiff", ".tif", ".avif", ".heif", ".heic"
})


def _get_pdfium() -> Any:
    try:
        import pypdfium2 as pdfium  # type: ignore[import-not-found]
        return pdfium
    except ImportError:
        return None


def _require_pdfium() -> Any:
    pdfium = _get_pdfium()
    if pdfium is None:
        raise RuntimeError(
            "PDF reading requires 'pypdfium2'. Install with: pip install pypdfium2"
        )
    return pdfium


def _ensure_heif_registered() -> bool:
    global _heif_registered
    if _heif_registered is not None:
        return _heif_registered
    with _INIT_LOCK:
        if _heif_registered is not None:
            return _heif_registered
        try:
            import pillow_heif  # type: ignore[import-not-found]
            pillow_heif.register_heif_opener()
            _heif_registered = True
        except Exception:
            _heif_registered = False
        return _heif_registered


def _has_avif_support() -> bool:
    global _avif_registered
    if features.check("avif"):
        return True
    if _avif_registered is not None:
        return _avif_registered
    with _INIT_LOCK:
        if _avif_registered is not None:
            return _avif_registered
        try:
            import pillow_heif  # type: ignore[import-not-found]
            if hasattr(pillow_heif, "register_avif_opener"):
                pillow_heif.register_avif_opener()
            else:
                pillow_heif.register_heif_opener()
            _avif_registered = "AVIF" in Image.SAVE or "AVIF" in Image.OPEN
        except Exception:
            _avif_registered = False
        return _avif_registered


def _get_rawpy() -> Any:
    try:
        import rawpy  # type: ignore[import-not-found]
        return rawpy
    except ImportError:
        return None


def _require_rawpy() -> Any:
    rawpy = _get_rawpy()
    if rawpy is None:
        raise RuntimeError(
            "RAW format requires 'rawpy'. Install with: pip install imageconvert[raw]"
        )
    return rawpy


def _set_windows_ctime(filepath: str, timestamp: float) -> None:
    if os.name != "nt":
        return
    try:
        class _FILETIME(ctypes.Structure):
            _fields_ = [
                ("dwLowDateTime", ctypes.c_uint32),
                ("dwHighDateTime", ctypes.c_uint32),
            ]

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        kernel32.CreateFileW.argtypes = [
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
        ]
        kernel32.CreateFileW.restype = ctypes.c_void_p
        kernel32.SetFileTime.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_FILETIME),
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        kernel32.SetFileTime.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int

        filetime_val = int(timestamp * 10_000_000) + 116444736000000000
        ft = _FILETIME(
            dwLowDateTime=filetime_val & 0xFFFFFFFF,
            dwHighDateTime=(filetime_val >> 32) & 0xFFFFFFFF,
        )

        # FILE_WRITE_ATTRIBUTES = 0x0100, FILE_SHARE_READ|WRITE|DELETE = 0x07,
        # OPEN_EXISTING = 3, FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
        handle = kernel32.CreateFileW(str(filepath), 0x0100, 0x07, None, 3, 0x02000000, None)
        if handle in (None, 0, -1, 0xFFFFFFFF, 0xFFFFFFFFFFFFFFFF):
            return
        try:
            kernel32.SetFileTime(handle, ctypes.byref(ft), None, None)
        finally:
            kernel32.CloseHandle(handle)
    except (AttributeError, OSError):
        pass


def _pdf_encode_str(val: str) -> bytes:
    try:
        raw = val.encode("ascii")
        escaped = (
            raw.replace(b"\\", b"\\\\")
            .replace(b"(", b"\\(")
            .replace(b")", b"\\)")
            .replace(b"\r", b"\\r")
            .replace(b"\n", b"\\n")
        )
        return b"(" + escaped + b")"
    except UnicodeEncodeError:
        utf16 = b"\xfe\xff" + val.encode("utf-16-be")
        return b"<" + utf16.hex().encode("ascii") + b">"


class _StreamingPdfWriter:
    """Pure-Python O(1)-memory streaming PDF 1.4 writer for JPEG XObject pages."""

    def __init__(self, fp: io.BufferedWriter) -> None:
        self._fp = fp
        self._pages_id = 1
        self._next_id = 2
        self._offsets: Dict[int, int] = {}
        self._page_ids: List[int] = []
        self._fp.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")

    def _write_obj(self, obj_id: int, body: bytes) -> None:
        self._offsets[obj_id] = self._fp.tell()
        self._fp.write(f"{obj_id} 0 obj\n".encode("ascii"))
        self._fp.write(body)
        self._fp.write(b"\nendobj\n")

    def _add_obj(self, body: bytes) -> int:
        obj_id = self._next_id
        self._next_id += 1
        self._write_obj(obj_id, body)
        return obj_id

    def add_page(
        self,
        page_w: float,
        page_h: float,
        x0: float,
        y0: float,
        draw_w: float,
        draw_h: float,
        img_w: int,
        img_h: int,
        color_space: str,
        jpeg_bytes: bytes,
    ) -> None:
        im_id = self._next_id
        self._next_id += 1
        self._offsets[im_id] = self._fp.tell()
        self._fp.write(
            (
                f"{im_id} 0 obj\n"
                f"<< /Type /XObject /Subtype /Image /Width {img_w} /Height {img_h} "
                f"/ColorSpace /{color_space} /BitsPerComponent 8 /Filter /DCTDecode "
                f"/Length {len(jpeg_bytes)} >>\nstream\n"
            ).encode("ascii")
        )
        self._fp.write(jpeg_bytes)
        self._fp.write(b"\nendstream\nendobj\n")

        content = (
            f"q 0 0 {page_w:.4f} {page_h:.4f} re W n "
            f"{draw_w:.4f} 0 0 {draw_h:.4f} {x0:.4f} {y0:.4f} cm /Im0 Do Q"
        ).encode("ascii")
        c_id = self._add_obj(
            f"<< /Length {len(content)} >>\nstream\n".encode("ascii") + content + b"\nendstream"
        )

        page_body = (
            f"<< /Type /Page /Parent {self._pages_id} 0 R "
            f"/MediaBox [0 0 {page_w:.4f} {page_h:.4f}] "
            f"/Resources << /XObject << /Im0 {im_id} 0 R >> >> "
            f"/Contents {c_id} 0 R >>"
        ).encode("ascii")
        self._page_ids.append(self._add_obj(page_body))

    def finalize(self, metadata: Optional[Dict[str, str]] = None) -> None:
        kids = " ".join(f"{pid} 0 R" for pid in self._page_ids)
        self._write_obj(
            self._pages_id,
            f"<< /Type /Pages /Kids [{kids}] /Count {len(self._page_ids)} >>".encode("ascii"),
        )
        catalog_id = self._add_obj(
            f"<< /Type /Catalog /Pages {self._pages_id} 0 R >>".encode("ascii")
        )

        info_id: Optional[int] = None
        if metadata:
            entries: List[bytes] = []
            for key, pdf_key in _PDF_INFO_KEYS:
                val = metadata.get(key)
                if val:
                    entries.append(f"/{pdf_key} ".encode("ascii") + _pdf_encode_str(str(val)))
            if entries:
                info_id = self._add_obj(b"<< " + b" ".join(entries) + b" >>")

        total = self._next_id - 1
        xref_pos = self._fp.tell()
        self._fp.write(f"xref\n0 {total + 1}\n0000000000 65535 f \n".encode("ascii"))
        for obj_id in range(1, total + 1):
            self._fp.write(f"{self._offsets[obj_id]:010d} 00000 n \n".encode("ascii"))

        trailer = f"trailer\n<< /Size {total + 1} /Root {catalog_id} 0 R"
        if info_id is not None:
            trailer += f" /Info {info_id} 0 R"
        trailer += f" >>\nstartxref\n{xref_pos}\n%%EOF\n"
        self._fp.write(trailer.encode("ascii"))


def _decode_exif_str(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace").strip("\x00 ")
    return str(value).strip("\x00 ")


def _parse_rational(value: Any) -> Optional[Tuple[int, int]]:
    if isinstance(value, (tuple, list)) and len(value) == 2:
        num, den = value
        if den == 0:
            return None
        try:
            if not (math.isfinite(num) and math.isfinite(den)):
                return None
            return int(num), int(den)
        except (TypeError, ValueError):
            return None
    if hasattr(value, "numerator") and hasattr(value, "denominator"):
        try:
            num, den = value.numerator, value.denominator
            if den == 0:
                return None
            return int(num), int(den)
        except (TypeError, ValueError):
            return None
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            return None
        frac = Fraction(value).limit_denominator()
        return frac.numerator, frac.denominator
    return None


def _rational_to_float(value: Any) -> Optional[float]:
    parsed = _parse_rational(value)
    if parsed is None:
        return None
    num, den = parsed
    return num / den


def _parse_altitude_ref(value: Any) -> int:
    if isinstance(value, (bytes, bytearray)):
        return value[0] if len(value) > 0 else 0
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        return 1 if value.strip("\x00 ") == "1" else 0
    return 0


def _dms_to_decimal(dms: Any, ref: str, neg_ref: str) -> Optional[float]:
    if not isinstance(dms, (tuple, list)) or len(dms) != 3:
        return None
    deg = _rational_to_float(dms[0])
    minutes = _rational_to_float(dms[1])
    sec = _rational_to_float(dms[2])
    if deg is None or minutes is None or sec is None:
        return None
    value = deg + minutes / 60.0 + sec / 3600.0
    if ref == neg_ref:
        value = -value
    return value


def _extract_exif_dict(exif: Image.Exif) -> Dict[str, Dict[int, Any]]:
    result: Dict[str, Dict[int, Any]] = {}
    zeroth = {k: v for k, v in exif.items() if k not in _EXIF_POINTER_TAGS}
    if zeroth:
        result["0th"] = zeroth
    try:
        exif_ifd = dict(exif.get_ifd(ExifTags.IFD.Exif))
        if exif_ifd:
            result["Exif"] = exif_ifd
    except Exception:
        pass
    try:
        gps_ifd = dict(exif.get_ifd(ExifTags.IFD.GPSInfo))
        if gps_ifd:
            result["GPS"] = gps_ifd
    except Exception:
        pass
    return result


def _extract_doc_pdf_meta(exif_dict: Dict[str, Dict[int, Any]]) -> Dict[str, str]:
    zeroth = exif_dict.get("0th", {})
    pdf_meta: Dict[str, str] = {}
    if ExifTags.Base.DocumentName in zeroth:
        pdf_meta["title"] = _decode_exif_str(zeroth[ExifTags.Base.DocumentName])
    if ExifTags.Base.Artist in zeroth:
        pdf_meta["author"] = _decode_exif_str(zeroth[ExifTags.Base.Artist])
    return pdf_meta


def _exif_has_sub_ifds(exif_bytes: bytes) -> bool:
    try:
        exif = Image.Exif()
        exif.load(exif_bytes)
        return bool(
            exif.get_ifd(ExifTags.IFD.Exif)
            or exif.get_ifd(ExifTags.IFD.GPSInfo)
            or exif.get_ifd(ExifTags.IFD.Interop)
        )
    except Exception:
        return False


def _exif_bytes_from_metadata(metadata: Dict[str, Any]) -> Optional[bytes]:
    raw_bytes = metadata.get("exif_bytes")
    if isinstance(raw_bytes, bytes) and raw_bytes:
        return raw_bytes

    exif_val = metadata.get("exif")
    if isinstance(exif_val, bytes) and exif_val:
        return exif_val
    if isinstance(exif_val, Image.Exif):
        b = exif_val.tobytes()
        return b if b else None
    if isinstance(exif_val, dict):
        exif_obj = Image.Exif()
        for k, v in exif_val.get("0th", {}).items():
            if k not in _EXIF_POINTER_TAGS:
                exif_obj[k] = v
        if exif_val.get("Exif"):
            exif_obj[ExifTags.IFD.Exif] = dict(exif_val["Exif"])
        if exif_val.get("GPS"):
            exif_obj[ExifTags.IFD.GPSInfo] = dict(exif_val["GPS"])
        b = exif_obj.tobytes()
        return b if b else None
    return None


def _is_valid_dpi(dpi: Any) -> bool:
    if not isinstance(dpi, (tuple, list)) or len(dpi) != 2:
        return False
    try:
        x, y = float(dpi[0]), float(dpi[1])
        return math.isfinite(x) and math.isfinite(y) and x > 0 and y > 0
    except (TypeError, ValueError):
        return False


def _prepare_rgb(image: Image.Image) -> Image.Image:
    if image.mode == "RGB":
        return image
    if image.mode in ("RGBA", "LA", "PA") or (
        image.mode == "P" and "transparency" in image.info
    ):
        rgba = image.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba)
        return bg
    if image.mode in ("I;16", "I;16L", "I;16B", "I"):
        extrema = image.getextrema()
        if isinstance(extrema, (tuple, list)) and len(extrema) == 2 and extrema[1] > 255:
            return image.point(lambda x: x * (1.0 / 256.0)).convert("L").convert("RGB")
        return image.convert("L").convert("RGB")
    return image.convert("RGB")


def _strip_metadata_from_image(image: Image.Image) -> None:
    for key in _STRIP_INFO_KEYS:
        image.info.pop(key, None)


def _exif_transpose_safe(image: Image.Image, metadata: Dict[str, Any]) -> Image.Image:
    try:
        exif_bytes = metadata.get("exif_bytes")
        if exif_bytes and "exif" not in image.info:
            image.info["exif"] = exif_bytes
        transposed = ImageOps.exif_transpose(image)
        return transposed if transposed is not None else image
    except Exception:
        return image


def _compute_pdf_image_rect(
    img_w: int, img_h: int, page_w: float, page_h: float, fit_method: str
) -> Tuple[float, float, float, float]:
    if img_w <= 0 or img_h <= 0:
        raise ValueError(f"Invalid image dimensions: {img_w}x{img_h}")
    method = fit_method.lower()
    if method == "contain":
        scale = min(page_w / img_w, page_h / img_h)
        new_w, new_h = img_w * scale, img_h * scale
        x0 = (page_w - new_w) / 2.0
        y0 = (page_h - new_h) / 2.0
    elif method == "cover":
        scale = max(page_w / img_w, page_h / img_h)
        new_w, new_h = img_w * scale, img_h * scale
        x0 = (page_w - new_w) / 2.0
        y0 = (page_h - new_h) / 2.0
    elif method == "stretch":
        x0, y0, new_w, new_h = 0.0, 0.0, page_w, page_h
    else:
        raise ValueError(
            f"Unsupported fit_method: {fit_method!r}. Expected 'contain', 'cover', or 'stretch'."
        )
    return x0, y0, x0 + new_w, y0 + new_h


def _normalize_pdf_metadata(raw_meta: Optional[Dict[str, Any]]) -> Dict[str, str]:
    raw_meta = raw_meta or {}
    return {
        "title": raw_meta.get("Title") or raw_meta.get("title") or "",
        "author": raw_meta.get("Author") or raw_meta.get("author") or "",
        "subject": raw_meta.get("Subject") or raw_meta.get("subject") or "",
        "keywords": raw_meta.get("Keywords") or raw_meta.get("keywords") or "",
        "creator": raw_meta.get("Creator") or raw_meta.get("creator") or "",
        "producer": raw_meta.get("Producer") or raw_meta.get("producer") or "",
    }


def _render_pdfium_page(
    page: Any, scale_x: float, scale_y: Optional[float] = None
) -> Image.Image:
    """Render a pypdfium2 page into an owned RGB PIL.Image (caller holds _PDFIUM_LOCK)."""
    bitmap = page.render(scale=scale_x)
    try:
        pil_view = bitmap.to_pil()
        image = pil_view.copy() if pil_view.mode == "RGB" else pil_view.convert("RGB")
    finally:
        bitmap.close()
    if scale_y is not None and abs(scale_x - scale_y) > 1e-3:
        new_h = max(1, round(image.height * scale_y / scale_x))
        image = image.resize((image.width, new_h), Image.Resampling.BILINEAR)
    return image


def _save_raster_image(
    image: Image.Image,
    output_path: str,
    output_ext: str,
    save_options: Dict[str, Any],
) -> None:
    image_format = _EXT_TO_FORMAT[output_ext]
    if output_ext in (".tiff", ".tif"):
        exif_bytes = save_options.get("exif")
        if exif_bytes and _exif_has_sub_ifds(exif_bytes):
            save_options.pop("compression", None)
        try:
            image.save(output_path, format=image_format, **save_options)
            return
        except RuntimeError:
            if "compression" not in save_options:
                raise
            retry_opts = dict(save_options)
            retry_opts.pop("compression", None)
            image.save(output_path, format=image_format, **retry_opts)
            return

    if output_ext in _HEIF_EXTENSIONS:
        if not _ensure_heif_registered():
            raise RuntimeError(
                "HEIF/HEIC format requires 'pillow-heif'. Install with: pip install pillow-heif"
            )
    elif output_ext == ".avif" and not _has_avif_support():
        raise RuntimeError(
            "AVIF format requires Pillow>=11.3.0 with libavif or 'pillow-heif'."
        )

    image.save(output_path, format=image_format, **save_options)


def _extract_camera_and_gps(
    exif_data: Dict[str, Dict[int, Any]]
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, float]]]:
    camera: Optional[Dict[str, Any]] = None
    zeroth = exif_data.get("0th", {})
    exif_ifd = exif_data.get("Exif", {})

    make_raw = zeroth.get(ExifTags.Base.Make)
    model_raw = zeroth.get(ExifTags.Base.Model)
    exposure_settings: Dict[str, Any] = {}

    if ExifTags.Base.ExposureTime in exif_ifd:
        parsed_exp = _parse_rational(exif_ifd[ExifTags.Base.ExposureTime])
        if parsed_exp is not None:
            exposure_settings["exposure_time"] = f"{parsed_exp[0]}/{parsed_exp[1]}s"

    if ExifTags.Base.FNumber in exif_ifd:
        f_num = _rational_to_float(exif_ifd[ExifTags.Base.FNumber])
        if f_num is not None:
            exposure_settings["f_number"] = f"f/{f_num:.1f}"

    if ExifTags.Base.ISOSpeedRatings in exif_ifd:
        exposure_settings["iso"] = exif_ifd[ExifTags.Base.ISOSpeedRatings]

    if make_raw is not None or model_raw is not None or exposure_settings:
        camera = {}
        if make_raw is not None:
            camera["make"] = _decode_exif_str(make_raw)
        if model_raw is not None:
            camera["model"] = _decode_exif_str(model_raw)
        if exposure_settings:
            camera["exposure"] = exposure_settings

    gps_info: Dict[str, float] = {}
    gps_data = exif_data.get("GPS", {})
    if gps_data:
        if ExifTags.GPS.GPSLatitudeRef in gps_data and ExifTags.GPS.GPSLatitude in gps_data:
            lat_ref = _decode_exif_str(gps_data[ExifTags.GPS.GPSLatitudeRef]).upper()
            lat_val = _dms_to_decimal(gps_data[ExifTags.GPS.GPSLatitude], lat_ref, "S")
            if lat_val is not None:
                gps_info["latitude"] = lat_val

        if ExifTags.GPS.GPSLongitudeRef in gps_data and ExifTags.GPS.GPSLongitude in gps_data:
            lon_ref = _decode_exif_str(gps_data[ExifTags.GPS.GPSLongitudeRef]).upper()
            lon_val = _dms_to_decimal(gps_data[ExifTags.GPS.GPSLongitude], lon_ref, "W")
            if lon_val is not None:
                gps_info["longitude"] = lon_val

        if ExifTags.GPS.GPSAltitude in gps_data:
            alt_val = _rational_to_float(gps_data[ExifTags.GPS.GPSAltitude])
            if alt_val is not None:
                if _parse_altitude_ref(gps_data.get(ExifTags.GPS.GPSAltitudeRef, 0)) == 1:
                    alt_val = -alt_val
                gps_info["altitude"] = alt_val

    return camera, (gps_info if gps_info else None)


def _has_camera_or_exif_tags(exif_obj: Image.Exif) -> bool:
    try:
        if exif_obj.get_ifd(ExifTags.IFD.Exif) or exif_obj.get_ifd(ExifTags.IFD.GPSInfo):
            return True
    except Exception:
        pass
    return any(tag in exif_obj for tag in _CAMERA_MARKER_TAGS)


def _read_exif_from_image(
    img: Image.Image, *, parse_exif: bool = True
) -> Tuple[Optional[bytes], Dict[str, Dict[int, Any]]]:
    exif_bytes = img.info.get("exif")

    if not parse_exif:
        if isinstance(exif_bytes, bytes) and exif_bytes:
            return exif_bytes, {}
        if img.format == "TIFF":
            try:
                exif_obj = img.getexif()
                if len(exif_obj) > 0 and _has_camera_or_exif_tags(exif_obj):
                    serialized = exif_obj.tobytes()
                    if serialized:
                        return serialized, {}
            except Exception:
                pass
        return None, {}

    exif_dict: Dict[str, Dict[int, Any]] = {}
    if isinstance(exif_bytes, bytes) and exif_bytes:
        try:
            exif_obj = Image.Exif()
            exif_obj.load(exif_bytes)
            exif_dict = _extract_exif_dict(exif_obj)
            return exif_bytes, exif_dict
        except Exception:
            pass

    try:
        exif_obj = img.getexif()
        if len(exif_obj) > 0:
            exif_dict = _extract_exif_dict(exif_obj)
            # Only synthesize raw bytes if exif_obj carries camera/EXIF data rather
            # than bare TIFF image geometry tags (which Pillow populates for every TIFF).
            if exif_bytes is None and (
                "Exif" in exif_dict
                or "GPS" in exif_dict
                or any(tag in exif_dict.get("0th", {}) for tag in _CAMERA_MARKER_TAGS)
            ):
                serialized = exif_obj.tobytes()
                if serialized:
                    exif_bytes = serialized
    except Exception:
        pass

    return (exif_bytes if isinstance(exif_bytes, bytes) and exif_bytes else None), exif_dict


def _raw_array_to_image(rgb: Any) -> Image.Image:
    if hasattr(rgb, "shape") and hasattr(rgb, "tobytes"):
        shape = rgb.shape
        if len(shape) == 3 and shape[2] == 3:
            return Image.frombytes("RGB", (int(shape[1]), int(shape[0])), rgb.tobytes())
    return Image.fromarray(rgb)


class ImageConvert:
    """
    A class for converting images between different formats while preserving metadata.

    This class provides static/class methods for converting individual images, batch processing
    directories, and extracting image metadata.
    """

    SUPPORTED_EXTENSIONS = [
        ".jpg", ".jpeg", ".png", ".bmp", ".tiff", ".tif",
        ".webp", ".heif", ".heic", ".raw", ".avif",
        ".jfif", ".pdf",
    ]

    EXIF_SUPPORTED_FORMATS = [
        ".jpg", ".jpeg", ".jfif", ".png", ".tiff", ".tif",
        ".webp", ".avif", ".heif", ".heic",
    ]

    @staticmethod
    def get_extension(filename: Union[str, Path]) -> str:
        """
        Extract the file extension from a filename.

        Args:
            filename (Union[str, Path]): The path or filename to extract extension from.

        Returns:
            str: The lowercase file extension including the dot (e.g., '.jpg').
        """
        return os.path.splitext(str(filename))[1].lower()

    @classmethod
    def is_supported_format(cls, filename: Union[str, Path]) -> bool:
        """
        Check if the file format is supported in the current environment.

        Args:
            filename (Union[str, Path]): The path or filename to check.

        Returns:
            bool: True if the format is supported, False otherwise.
        """
        ext = cls.get_extension(filename)
        if ext not in cls.SUPPORTED_EXTENSIONS:
            return False
        if ext == ".avif":
            return _has_avif_support()
        if ext in _HEIF_EXTENSIONS:
            return _ensure_heif_registered()
        if ext == ".raw":
            return _get_rawpy() is not None
        return True

    @staticmethod
    def _read_timestamps(path: Union[str, Path]) -> Dict[str, Any]:
        st = os.stat(path)
        return {
            "created": st.st_ctime,
            "modified": st.st_mtime,
            "accessed": st.st_atime,
            "atime_ns": st.st_atime_ns,
            "mtime_ns": st.st_mtime_ns,
        }

    @classmethod
    def _prepare_pdf_jpeg_stream(
        cls,
        img_path: Union[str, Path],
        quality: int,
        *,
        need_doc_exif: bool = False,
        need_timestamps: bool = False,
    ) -> Tuple[bytes, int, int, str, Dict[str, str], Optional[Dict[str, Any]]]:
        """Prepare a JPEG byte stream (zero-decode fast-path when possible) for PDF embedding."""
        path_obj = Path(img_path)
        ext = cls.get_extension(path_obj)

        if ext in _JPEG_EXTENSIONS and quality >= 95:
            with Image.open(str(path_obj)) as probe:
                probe_w, probe_h = probe.size
                probe_mode = probe.mode
                exif_obj = probe.getexif()
                orient = exif_obj.get(ExifTags.Base.Orientation, 1)
                doc_meta = (
                    _extract_doc_pdf_meta(_extract_exif_dict(exif_obj)) if need_doc_exif else {}
                )
            if orient in (None, 1) and probe_mode in ("RGB", "L"):
                timestamps = cls._read_timestamps(path_obj) if need_timestamps else None
                color_space = "DeviceGray" if probe_mode == "L" else "DeviceRGB"
                return path_obj.read_bytes(), probe_w, probe_h, color_space, doc_meta, timestamps

        img, img_metadata = cls._load_image(path_obj, parse_exif=need_doc_exif)
        img = _exif_transpose_safe(img, img_metadata)
        if img.mode == "L":
            target_img = img
            color_space = "DeviceGray"
        else:
            target_img = _prepare_rgb(img)
            color_space = "DeviceRGB"

        buf = io.BytesIO()
        target_img.save(buf, format="JPEG", quality=quality)
        doc_meta = _extract_doc_pdf_meta(img_metadata.get("exif", {})) if need_doc_exif else {}
        timestamps = img_metadata.get("file_timestamps") if need_timestamps else None
        return buf.getvalue(), target_img.width, target_img.height, color_space, doc_meta, timestamps

    @classmethod
    def _load_image(
        cls,
        input_path: Union[str, Path],
        dpi: Optional[Tuple[float, float]] = None,
        *,
        parse_exif: bool = True,
    ) -> Tuple[Image.Image, Dict[str, Any]]:
        """
        Internal method to load an image and its metadata into memory.

        Input file handles are closed before returning (zero-copy), making in-place conversion safe.
        """
        input_str = str(input_path)
        ext = cls.get_extension(input_str)
        metadata: Dict[str, Any] = {
            "file_timestamps": cls._read_timestamps(input_str),
        }

        if ext in _RASTER_EXTENSIONS:
            if ext in _HEIF_EXTENSIONS:
                if not _ensure_heif_registered():
                    raise RuntimeError(
                        "HEIF/HEIC format requires 'pillow-heif'. Install with: pip install pillow-heif"
                    )
            elif ext == ".avif" and not _has_avif_support():
                raise RuntimeError(
                    "AVIF format requires Pillow>=11.3.0 with libavif or 'pillow-heif'."
                )

            with open(input_str, "rb") as fp:
                image = Image.open(fp)
                image.load()
                exif_bytes, exif_dict = _read_exif_from_image(image, parse_exif=parse_exif)
                info = dict(image.info)

            if exif_bytes:
                metadata["exif_bytes"] = exif_bytes
            if exif_dict:
                metadata["exif"] = exif_dict
            for key, value in info.items():
                if key != "exif":
                    metadata[key] = value
            return image, metadata

        if ext == ".raw":
            rawpy = _require_rawpy()
            with rawpy.imread(input_str) as raw:
                rgb = raw.postprocess()
                try:
                    if hasattr(raw, "metadata") and raw.metadata is not None:
                        metadata["raw_metadata"] = raw.metadata
                except Exception:
                    pass
            return _raw_array_to_image(rgb), metadata

        if ext == ".pdf":
            pdfium = _require_pdfium()
            with _PDFIUM_LOCK:
                pdf_doc = pdfium.PdfDocument(input_str)
                try:
                    page_count = len(pdf_doc)
                    if page_count == 0:
                        raise ValueError(f"PDF file has no pages: {input_str}")

                    norm_meta = _normalize_pdf_metadata(pdf_doc.get_metadata_dict())
                    metadata["pdf_info"] = {
                        "page_count": page_count,
                        "title": norm_meta["title"],
                        "author": norm_meta["author"],
                        "subject": norm_meta["subject"],
                        "keywords": norm_meta["keywords"],
                    }

                    page = pdf_doc[0]
                    try:
                        if dpi and _is_valid_dpi(dpi):
                            scale_x = float(dpi[0]) / 72.0
                            scale_y = float(dpi[1]) / 72.0
                        else:
                            scale_x = 2.0
                            scale_y = None
                        image = _render_pdfium_page(page, scale_x, scale_y)
                    finally:
                        page.close()
                finally:
                    pdf_doc.close()
            return image, metadata

        raise ValueError(f"Unsupported file format: {ext}")

    @staticmethod
    def _apply_metadata(
        image: Image.Image, metadata: Dict[str, Any], output_ext: str
    ) -> Tuple[Image.Image, Dict[str, Any]]:
        """
        Internal method to apply metadata to an image and build Pillow save options.
        """
        save_options: Dict[str, Any] = {}
        ext = output_ext.lower()

        if ext in ImageConvert.EXIF_SUPPORTED_FORMATS:
            try:
                exif_bytes = _exif_bytes_from_metadata(metadata)
                if exif_bytes:
                    save_options["exif"] = exif_bytes
            except Exception as e:
                print(f"Warning: Could not apply EXIF data: {e}")

        icc_profile = metadata.get("icc_profile")
        if isinstance(icc_profile, bytes) and icc_profile and ext in _ICC_SUPPORTED_EXTENSIONS:
            save_options["icc_profile"] = icc_profile

        meta_dpi = metadata.get("dpi")
        if ext in _DPI_SUPPORTED_EXTENSIONS and _is_valid_dpi(meta_dpi):
            save_options["dpi"] = (float(meta_dpi[0]), float(meta_dpi[1]))

        for key, value in metadata.items():
            if key not in _METADATA_EXCLUDE_KEYS and isinstance(value, (str, int, float, bytes)):
                image.info[key] = value
        return image, save_options

    @staticmethod
    def _apply_file_timestamps(
        output_path: Union[str, Path], timestamps: Dict[str, Any]
    ) -> None:
        """
        Internal method to apply original timestamps to a file.
        """
        out_str = str(output_path)
        if "atime_ns" in timestamps and "mtime_ns" in timestamps:
            os.utime(out_str, ns=(timestamps["atime_ns"], timestamps["mtime_ns"]))
        else:
            os.utime(out_str, (timestamps["accessed"], timestamps["modified"]))
        if os.name == "nt" and "created" in timestamps:
            _set_windows_ctime(out_str, timestamps["created"])

    @classmethod
    def convert(
        cls,
        input_path: Union[str, Path],
        output_path: Union[str, Path],
        quality: int = 95,
        dpi: Optional[tuple] = None,
        preserve_metadata: bool = True,
        preserve_timestamps: bool = True,
    ) -> str:
        """
        Convert an image from one format to another.

        Args:
            input_path (Union[str, Path]): Path to the input image file.
            output_path (Union[str, Path]): Path for the output image file.
            quality (int, optional): Quality setting for lossy formats (1-100). Defaults to 95.
            dpi (Optional[tuple], optional): DPI setting as (x, y) tuple. Defaults to None.
            preserve_metadata (bool, optional): Whether to preserve image metadata. Defaults to True.
            preserve_timestamps (bool, optional): Whether to preserve file timestamps. Defaults to True.

        Returns:
            str: Path to the output file.

        Raises:
            FileNotFoundError: If the input file does not exist.
            ValueError: If input/output format or quality is invalid.
            RuntimeError: If an optional format backend is missing.
            NotImplementedError: If conversion to RAW is attempted.
        """
        if not (1 <= quality <= 100):
            raise ValueError("quality must be between 1 and 100")

        input_str = str(input_path)
        output_str = str(output_path)

        if not os.path.exists(input_str):
            raise FileNotFoundError(f"Input file not found: {input_str}")

        input_ext = cls.get_extension(input_str)
        output_ext = cls.get_extension(output_str)

        if output_ext == ".raw":
            raise NotImplementedError("Conversion to RAW is not supported")
        if input_ext == ".raw" and _get_rawpy() is None:
            raise RuntimeError(
                "RAW format requires 'rawpy'. Install with: pip install imageconvert[raw]"
            )
        if (input_ext in _HEIF_EXTENSIONS or output_ext in _HEIF_EXTENSIONS) and not _ensure_heif_registered():
            raise RuntimeError(
                "HEIF/HEIC format requires 'pillow-heif'. Install with: pip install pillow-heif"
            )
        if (input_ext == ".avif" or output_ext == ".avif") and not _has_avif_support():
            raise RuntimeError(
                "AVIF format requires Pillow>=11.3.0 with libavif or 'pillow-heif'."
            )
        if input_ext == ".pdf" and _get_pdfium() is None:
            raise RuntimeError(
                "PDF reading requires 'pypdfium2'. Install with: pip install pypdfium2"
            )

        if not cls.is_supported_format(input_str):
            raise ValueError(f"Unsupported input format: {input_ext}")
        if not cls.is_supported_format(output_str):
            raise ValueError(f"Unsupported output format: {output_ext}")

        Path(output_str).parent.mkdir(parents=True, exist_ok=True)

        if output_ext == ".pdf":
            if input_ext == ".pdf":
                pdfium = _require_pdfium()
                timestamps = cls._read_timestamps(input_str) if preserve_timestamps else None
                same_file = Path(input_str).resolve() == Path(output_str).resolve()
                with _PDFIUM_LOCK:
                    pdf_doc = pdfium.PdfDocument(input_str)
                    try:
                        if same_file:
                            buf = io.BytesIO()
                            pdf_doc.save(buf)
                            pdf_bytes: Optional[bytes] = buf.getvalue()
                        else:
                            pdf_doc.save(output_str)
                            pdf_bytes = None
                    finally:
                        pdf_doc.close()
                if pdf_bytes is not None:
                    Path(output_str).write_bytes(pdf_bytes)
                if preserve_timestamps and timestamps is not None:
                    cls._apply_file_timestamps(output_str, timestamps)
                return output_str

            jpeg_bytes, img_w, img_h, color_space, pdf_meta, timestamps = (
                cls._prepare_pdf_jpeg_stream(
                    input_str,
                    quality,
                    need_doc_exif=preserve_metadata,
                    need_timestamps=preserve_timestamps,
                )
            )
            pdf_w, pdf_h = _PAGE_SIZES["letter"]
            x0, y0, x1, y1 = _compute_pdf_image_rect(img_w, img_h, pdf_w, pdf_h, "contain")

            out_path_obj = Path(output_str)
            tmp_name: Optional[str] = None
            try:
                with tempfile.NamedTemporaryFile(
                    dir=out_path_obj.parent, suffix=".tmp", delete=False
                ) as tmp_fp:
                    tmp_name = tmp_fp.name
                    writer = _StreamingPdfWriter(tmp_fp)
                    writer.add_page(
                        pdf_w,
                        pdf_h,
                        x0,
                        y0,
                        x1 - x0,
                        y1 - y0,
                        img_w,
                        img_h,
                        color_space,
                        jpeg_bytes,
                    )
                    writer.finalize(pdf_meta if (preserve_metadata and pdf_meta) else None)
                os.replace(tmp_name, out_path_obj)
                tmp_name = None
            finally:
                if tmp_name and os.path.exists(tmp_name):
                    try:
                        os.unlink(tmp_name)
                    except OSError:
                        pass

            if preserve_timestamps and timestamps is not None:
                cls._apply_file_timestamps(output_str, timestamps)
            return output_str

        image, metadata = cls._load_image(input_str, dpi=dpi, parse_exif=False)

        if not preserve_metadata or output_ext not in cls.EXIF_SUPPORTED_FORMATS:
            image = _exif_transpose_safe(image, metadata)

        if not preserve_metadata:
            _strip_metadata_from_image(image)

        save_options: Dict[str, Any] = {}
        if output_ext in _JPEG_EXTENSIONS:
            image = _prepare_rgb(image)
            save_options["quality"] = quality
            save_options["optimize"] = True
        elif output_ext == ".png":
            save_options["compress_level"] = 6
        elif output_ext in (".tiff", ".tif"):
            save_options["compression"] = "tiff_lzw"
        elif output_ext == ".webp":
            save_options["quality"] = quality
            save_options["method"] = 4
        elif output_ext == ".bmp":
            image = _prepare_rgb(image)
        elif output_ext == ".avif" or output_ext in _HEIF_EXTENSIONS:
            if image.mode not in ("L", "RGB", "RGBA"):
                if image.mode in ("LA", "PA") or (
                    image.mode == "P" and "transparency" in image.info
                ):
                    image = image.convert("RGBA")
                else:
                    image = _prepare_rgb(image)
            save_options["quality"] = quality

        if preserve_metadata:
            image, metadata_options = cls._apply_metadata(image, metadata, output_ext)
            save_options.update(metadata_options)

        if dpi is not None and output_ext in _DPI_SUPPORTED_EXTENSIONS:
            save_options["dpi"] = dpi

        _save_raster_image(image, output_str, output_ext, save_options)

        if preserve_timestamps and "file_timestamps" in metadata:
            cls._apply_file_timestamps(output_str, metadata["file_timestamps"])

        return output_str

    @classmethod
    def batch_convert(
        cls,
        input_dir: Union[str, Path],
        output_dir: Union[str, Path],
        output_format: Optional[str] = None,
        recursive: bool = False,
        quality: int = 95,
        preserve_metadata: bool = True,
        preserve_timestamps: bool = True,
        skip_existing: bool = True,
        workers: int = 1,
        stream: bool = False,
        progress_callback: Optional[Callable[[Path, Path, Optional[Exception]], None]] = None,
    ) -> Union[List[str], Generator[str, None, None]]:
        """
        Convert multiple images in a directory to a specified format.

        Args:
            input_dir (Union[str, Path]): Input directory containing images.
            output_dir (Union[str, Path]): Output directory for converted images.
            output_format (str, optional): Target format (e.g., '.webp' or 'webp').
                                          If None, preserves original format. Defaults to None.
            recursive (bool, optional): Whether to process subdirectories. Defaults to False.
            quality (int, optional): Quality setting for lossy formats (1-100). Defaults to 95.
            preserve_metadata (bool, optional): Whether to preserve image metadata. Defaults to True.
            preserve_timestamps (bool, optional): Whether to preserve file timestamps. Defaults to True.
            skip_existing (bool, optional): Skip up-to-date existing files. Defaults to True.
            workers (int, optional): Number of parallel worker threads. Defaults to 1 (sequential).
            stream (bool, optional): If True, yields each converted file path as it finishes.
                                     Defaults to False.
            progress_callback (Callable, optional): Called as progress_callback(input_path, output_path, error)
                                                    after each attempt. Defaults to None.

        Returns:
            List[str] | Generator[str, None, None]: List of converted paths, or generator if stream=True.
        """
        if workers < 1:
            raise ValueError("workers must be >= 1")
        if not (1 <= quality <= 100):
            raise ValueError("quality must be between 1 and 100")

        input_dir = Path(input_dir)
        output_dir = Path(output_dir)

        if not input_dir.exists():
            raise FileNotFoundError(f"Input directory not found: {input_dir}")

        norm_format: Optional[str] = None
        if output_format is not None:
            norm_format = f".{output_format.lstrip('.').lower()}"
            if norm_format == ".raw":
                raise NotImplementedError("Conversion to RAW is not supported")
            if norm_format in _HEIF_EXTENSIONS and not _ensure_heif_registered():
                raise RuntimeError(
                    "HEIF/HEIC format requires 'pillow-heif'. Install with: pip install pillow-heif"
                )
            if norm_format == ".avif" and not _has_avif_support():
                raise RuntimeError(
                    "AVIF format requires Pillow>=11.3.0 with libavif or 'pillow-heif'."
                )
            if not cls.is_supported_format(f"dummy{norm_format}"):
                raise ValueError(f"Unsupported output format: {output_format}")

        output_dir.mkdir(parents=True, exist_ok=True)
        in_resolved = input_dir.resolve()
        out_resolved = output_dir.resolve()
        skip_nested_out = (
            recursive
            and out_resolved != in_resolved
            and out_resolved.is_relative_to(in_resolved)
        )

        def iter_files() -> Iterable[Tuple[Path, Path]]:
            seen_outputs: Set[Path] = set()
            stack: List[Path] = [input_dir]
            while stack:
                current_dir = stack.pop()
                with os.scandir(current_dir) as entries:
                    for entry in entries:
                        if entry.is_dir(follow_symlinks=False):
                            if recursive:
                                if skip_nested_out and Path(entry.path).resolve() == out_resolved:
                                    continue
                                stack.append(Path(entry.path))
                            continue
                        if not entry.is_file():
                            continue
                        if not cls.is_supported_format(entry.name):
                            continue

                        input_file = Path(entry.path)
                        rel_path = input_file.relative_to(input_dir)
                        output_file = (
                            output_dir / rel_path.with_suffix(norm_format)
                            if norm_format
                            else output_dir / rel_path
                        )

                        out_key = output_file.resolve()
                        if out_key in seen_outputs:
                            print(
                                f"Warning: Skipping {input_file} due to colliding output path {output_file}"
                            )
                            continue

                        if skip_existing and output_file.exists():
                            try:
                                if os.path.getmtime(output_file) + 1e-3 >= entry.stat().st_mtime:
                                    continue
                            except OSError:
                                continue

                        seen_outputs.add(out_key)
                        output_file.parent.mkdir(parents=True, exist_ok=True)
                        yield input_file, output_file

        def stream_sequential(
            files_iter: Iterable[Tuple[Path, Path]]
        ) -> Generator[str, None, None]:
            for input_file, output_file in files_iter:
                try:
                    result = cls.convert(
                        input_file,
                        output_file,
                        quality=quality,
                        preserve_metadata=preserve_metadata,
                        preserve_timestamps=preserve_timestamps,
                    )
                    if progress_callback:
                        progress_callback(input_file, output_file, None)
                    yield result
                except Exception as e:
                    print(f"Error converting {input_file}: {e}")
                    if progress_callback:
                        progress_callback(input_file, output_file, e)

        def stream_parallel(
            files_iter: Iterable[Tuple[Path, Path]]
        ) -> Generator[str, None, None]:
            it = iter(files_iter)
            max_pending = workers * 4
            with ThreadPoolExecutor(max_workers=workers) as executor:
                pending: Dict[Any, Tuple[Path, Path]] = {}
                exhausted = False
                while not exhausted or pending:
                    while not exhausted and len(pending) < max_pending:
                        try:
                            input_file, output_file = next(it)
                        except StopIteration:
                            exhausted = True
                            break
                        future = executor.submit(
                            cls.convert,
                            input_file,
                            output_file,
                            quality=quality,
                            preserve_metadata=preserve_metadata,
                            preserve_timestamps=preserve_timestamps,
                        )
                        pending[future] = (input_file, output_file)
                    if not pending:
                        break
                    done, _ = wait(pending, return_when=FIRST_COMPLETED)
                    for future in done:
                        input_file, output_file = pending.pop(future)
                        try:
                            result_path = future.result()
                        except Exception as err:
                            print(f"Error converting {input_file}: {err}")
                            if progress_callback:
                                progress_callback(input_file, output_file, err)
                            continue
                        if progress_callback:
                            progress_callback(input_file, output_file, None)
                        yield result_path

        files_iter = iter_files()
        gen = stream_parallel(files_iter) if workers > 1 else stream_sequential(files_iter)
        return gen if stream else list(gen)

    @classmethod
    def get_image_info(cls, image_path: Union[str, Path]) -> Dict[str, Any]:
        """
        Extract detailed information from an image or PDF file without full pixel decoding.

        Args:
            image_path (Union[str, Path]): Path to the image file.

        Returns:
            Dict[str, Any]: Dictionary containing dimensions, format, mode, timestamps,
                            EXIF/camera/GPS data, RAW metadata, or PDF info.
        """
        path_obj = Path(image_path)
        if not path_obj.exists():
            raise FileNotFoundError(f"Image file not found: {path_obj}")

        ext = cls.get_extension(path_obj)
        if ext == ".raw" and _get_rawpy() is None:
            raise RuntimeError(
                "RAW format requires 'rawpy'. Install with: pip install imageconvert[raw]"
            )
        if ext in _HEIF_EXTENSIONS and not _ensure_heif_registered():
            raise RuntimeError(
                "HEIF/HEIC format requires 'pillow-heif'. Install with: pip install pillow-heif"
            )
        if ext == ".avif" and not _has_avif_support():
            raise RuntimeError(
                "AVIF format requires Pillow>=11.3.0 with libavif or 'pillow-heif'."
            )
        if ext == ".pdf" and _get_pdfium() is None:
            raise RuntimeError(
                "PDF reading requires 'pypdfium2'. Install with: pip install pypdfium2"
            )
        if not cls.is_supported_format(path_obj):
            raise ValueError(f"Unsupported image format: {path_obj.suffix}")

        timestamps = cls._read_timestamps(path_obj)

        if ext == ".pdf":
            pdfium = _require_pdfium()
            try:
                with _PDFIUM_LOCK:
                    pdf_doc = pdfium.PdfDocument(str(path_obj))
                    try:
                        page_count = len(pdf_doc)
                        norm_meta = _normalize_pdf_metadata(pdf_doc.get_metadata_dict())
                        info: Dict[str, Any] = {
                            "filename": path_obj.name,
                            "path": str(path_obj),
                            "format": "PDF",
                            "page_count": page_count,
                            "timestamps": timestamps,
                            "pdf_metadata": norm_meta,
                            "pdf_info": {
                                "page_count": page_count,
                                "title": norm_meta["title"],
                                "author": norm_meta["author"],
                                "subject": norm_meta["subject"],
                                "keywords": norm_meta["keywords"],
                            },
                        }
                        if page_count > 0:
                            width, height = pdf_doc.get_page_size(0)
                            info["width"] = width
                            info["height"] = height
                    finally:
                        pdf_doc.close()
                return info
            except Exception as e:
                raise ValueError(f"Error reading PDF file: {e}")

        if ext == ".raw":
            rawpy = _require_rawpy()
            with rawpy.imread(str(path_obj)) as raw:
                width = getattr(raw.sizes, "width", None)
                height = getattr(raw.sizes, "height", None)
                raw_metadata = getattr(raw, "metadata", None)
            info = {
                "filename": path_obj.name,
                "path": str(path_obj),
                "width": width,
                "height": height,
                "format": "RAW",
                "mode": "RGB",
                "timestamps": timestamps,
            }
            if raw_metadata is not None:
                info["raw_metadata"] = raw_metadata
            return info

        with Image.open(str(path_obj)) as image:
            info = {
                "filename": path_obj.name,
                "path": str(path_obj),
                "width": image.width,
                "height": image.height,
                "format": image.format,
                "mode": image.mode,
                "timestamps": timestamps,
            }
            _, exif_dict = _read_exif_from_image(image, parse_exif=True)
            extra_info = dict(image.info)

        if exif_dict:
            camera, gps_info = _extract_camera_and_gps(exif_dict)
            if camera:
                info["camera"] = camera
            if gps_info:
                info["gps"] = gps_info
            info["exif_raw"] = exif_dict

        for key, value in extra_info.items():
            if key not in _METADATA_EXCLUDE_KEYS and isinstance(value, (str, int, float)):
                info[key] = value

        return info

    @classmethod
    def pdf_to_images(
        cls,
        pdf_path: Union[str, Path],
        output_dir: Union[str, Path],
        format: str = ".jpg",
        quality: int = 95,
        dpi: int = 300,
        pages: Union[List[int], None] = None,
    ) -> List[str]:
        """
        Convert a PDF file directly in memory to a series of images, one per page.
        """
        if not (1 <= quality <= 100):
            raise ValueError("quality must be between 1 and 100")

        pdf_obj = Path(pdf_path)
        out_dir = Path(output_dir)
        if not pdf_obj.exists():
            raise FileNotFoundError(f"PDF file not found: {pdf_obj}")

        fmt = format.lower()
        if not fmt.startswith("."):
            fmt = f".{fmt}"
        if fmt == ".raw":
            raise NotImplementedError("Conversion to RAW is not supported")
        if fmt == ".pdf":
            raise ValueError("Output format for pdf_to_images must be an image format, not '.pdf'")
        if fmt in _HEIF_EXTENSIONS and not _ensure_heif_registered():
            raise RuntimeError(
                "HEIF/HEIC format requires 'pillow-heif'. Install with: pip install pillow-heif"
            )
        if fmt == ".avif" and not _has_avif_support():
            raise RuntimeError(
                "AVIF format requires Pillow>=11.3.0 with libavif or 'pillow-heif'."
            )
        if not cls.is_supported_format(f"dummy{fmt}"):
            raise ValueError(f"Unsupported output format: {format}")

        pdfium = _require_pdfium()
        out_dir.mkdir(parents=True, exist_ok=True)
        scale = dpi / 72.0

        save_options: Dict[str, Any] = {}
        if fmt in _DPI_SUPPORTED_EXTENSIONS:
            save_options["dpi"] = (dpi, dpi)
        if fmt in _JPEG_EXTENSIONS:
            save_options["quality"] = quality
            save_options["optimize"] = True
        elif fmt == ".png":
            save_options["compress_level"] = 6
        elif fmt in (".tiff", ".tif"):
            save_options["compression"] = "tiff_lzw"
        elif fmt == ".webp":
            save_options["quality"] = quality
            save_options["method"] = 4
        elif fmt == ".avif" or fmt in _HEIF_EXTENSIONS:
            save_options["quality"] = quality

        with _PDFIUM_LOCK:
            pdf_doc = pdfium.PdfDocument(str(pdf_obj))
            try:
                total = len(pdf_doc)
                if total == 0:
                    raise ValueError(f"PDF has no pages: {pdf_obj}")

                pages_to_process = (
                    list(range(total)) if pages is None else [p for p in pages if 0 <= p < total]
                )
                if not pages_to_process:
                    raise ValueError(f"No valid pages to process: {pages}")

                if len(pages_to_process) == 1:
                    p = pages_to_process[0]
                    page = pdf_doc[p]
                    try:
                        image = _render_pdfium_page(page, scale)
                    finally:
                        page.close()
                    final_out = out_dir / f"page_{p}{fmt}"
                    _save_raster_image(image, str(final_out), fmt, dict(save_options))
                    return [str(final_out)]

                max_workers = min(len(pages_to_process), os.cpu_count() or 4)
                max_pending = max_workers * 2
                results_by_idx: Dict[int, str] = {}

                with ThreadPoolExecutor(max_workers=max_workers) as executor:
                    pending: Dict[Any, Tuple[int, str]] = {}
                    for idx, p in enumerate(pages_to_process):
                        page = pdf_doc[p]
                        try:
                            image = _render_pdfium_page(page, scale)
                        finally:
                            page.close()
                        final_out = str(out_dir / f"page_{p}{fmt}")
                        future = executor.submit(
                            _save_raster_image, image, final_out, fmt, dict(save_options)
                        )
                        pending[future] = (idx, final_out)

                        while len(pending) >= max_pending:
                            done, _ = wait(pending, return_when=FIRST_COMPLETED)
                            for fut in done:
                                done_idx, done_path = pending.pop(fut)
                                fut.result()
                                results_by_idx[done_idx] = done_path

                    while pending:
                        done, _ = wait(pending, return_when=FIRST_COMPLETED)
                        for fut in done:
                            done_idx, done_path = pending.pop(fut)
                            fut.result()
                            results_by_idx[done_idx] = done_path

                return [results_by_idx[i] for i in range(len(pages_to_process))]
            finally:
                pdf_doc.close()

    @classmethod
    def images_to_pdf(
        cls,
        image_paths: List[Union[str, Path]],
        output_pdf: Union[str, Path],
        page_size: str = "A4",
        fit_method: str = "contain",
        quality: int = 95,
        metadata: Optional[Dict[str, str]] = None,
    ) -> str:
        """
        Convert multiple images to a single PDF file using a pure-Python streaming PDF 1.4 writer.
        """
        if not image_paths:
            raise ValueError("No images provided")
        if not (1 <= quality <= 100):
            raise ValueError("quality must be between 1 and 100")

        fit_method_norm = fit_method.lower()
        if fit_method_norm not in ("contain", "cover", "stretch"):
            raise ValueError(
                f"Unsupported fit_method: {fit_method!r}. Expected 'contain', 'cover', or 'stretch'."
            )

        paths = [Path(p) for p in image_paths]
        output_path = Path(output_pdf)

        missing_files = [str(p) for p in paths if not p.exists()]
        if missing_files:
            raise FileNotFoundError(f"Image files not found: {', '.join(missing_files)}")

        valid_images = [p for p in paths if cls.is_supported_format(p)]
        if not valid_images:
            raise ValueError("No valid image formats found in the provided list")

        page_width, page_height = _PAGE_SIZES.get(page_size.lower(), _PAGE_SIZES["a4"])
        output_path.parent.mkdir(parents=True, exist_ok=True)

        pages_added = 0
        tmp_name: Optional[str] = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=output_path.parent, suffix=".tmp", delete=False
            ) as tmp_fp:
                tmp_name = tmp_fp.name
                writer = _StreamingPdfWriter(tmp_fp)

                for img_path in valid_images:
                    try:
                        jpeg_bytes, img_w, img_h, color_space, _, _ = (
                            cls._prepare_pdf_jpeg_stream(
                                img_path,
                                quality,
                                need_doc_exif=False,
                                need_timestamps=False,
                            )
                        )
                        x0, y0, x1, y1 = _compute_pdf_image_rect(
                            img_w, img_h, page_width, page_height, fit_method_norm
                        )
                        writer.add_page(
                            page_width,
                            page_height,
                            x0,
                            y0,
                            x1 - x0,
                            y1 - y0,
                            img_w,
                            img_h,
                            color_space,
                            jpeg_bytes,
                        )
                        pages_added += 1
                    except Exception as e:
                        print(f"Error processing image {img_path}: {e}")
                        continue

                if pages_added == 0:
                    raise ValueError("No images could be processed into PDF")

                writer.finalize(metadata)

            os.replace(tmp_name, output_path)
            tmp_name = None
        finally:
            if tmp_name and os.path.exists(tmp_name):
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass

        return str(output_path)
