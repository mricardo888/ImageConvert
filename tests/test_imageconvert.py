from __future__ import annotations

import ast
import importlib.util
import os
import sys
import time
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pillow_heif
import pypdfium2 as pdfium
import pytest
from PIL import ExifTags, Image, ImageChops, ImageCms
from PIL.TiffImagePlugin import IFDRational

from imageconvert import ImageConvert

pillow_heif.register_heif_opener()


def _make_rich_exif(
    *,
    make: str | None = "Apple",
    model: str | None = "iPhone 15 Pro",
    exposure: IFDRational | None = IFDRational(1, 125),
    f_number: IFDRational | None = IFDRational(28, 10),
    iso: int | None = 400,
    orientation: int | None = 1,
    lat_ref: str = "S\x00",
    lat: tuple = (IFDRational(33, 1), IFDRational(51, 1), IFDRational(54, 1)),
    lon_ref: str = "W\x00",
    lon: tuple = (IFDRational(70, 1), IFDRational(39, 1), IFDRational(0, 1)),
    alt_ref: bytes | int = b"\x01",
    alt: IFDRational = IFDRational(12, 1),
    doc_name: str | None = "Test Document",
    artist: str | None = "Ricardo",
) -> bytes:
    exif = Image.Exif()
    if make is not None:
        exif[ExifTags.Base.Make] = make
    if model is not None:
        exif[ExifTags.Base.Model] = model
    if orientation is not None:
        exif[ExifTags.Base.Orientation] = orientation
    if doc_name is not None:
        exif[ExifTags.Base.DocumentName] = doc_name
    if artist is not None:
        exif[ExifTags.Base.Artist] = artist

    exif_ifd: dict = {}
    if exposure is not None:
        exif_ifd[ExifTags.Base.ExposureTime] = exposure
    if f_number is not None:
        exif_ifd[ExifTags.Base.FNumber] = f_number
    if iso is not None:
        exif_ifd[ExifTags.Base.ISOSpeedRatings] = iso
    if exif_ifd:
        exif[ExifTags.IFD.Exif] = exif_ifd

    gps_ifd: dict = {}
    if lat_ref is not None and lat is not None:
        gps_ifd[ExifTags.GPS.GPSLatitudeRef] = lat_ref
        gps_ifd[ExifTags.GPS.GPSLatitude] = lat
    if lon_ref is not None and lon is not None:
        gps_ifd[ExifTags.GPS.GPSLongitudeRef] = lon_ref
        gps_ifd[ExifTags.GPS.GPSLongitude] = lon
    if alt is not None:
        gps_ifd[ExifTags.GPS.GPSAltitudeRef] = alt_ref
        gps_ifd[ExifTags.GPS.GPSAltitude] = alt
    if gps_ifd:
        exif[ExifTags.IFD.GPSInfo] = gps_ifd

    return exif.tobytes()


def _make_icc_profile() -> bytes:
    return ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()


def _create_sample_jpg(path: Path, size: tuple[int, int] = (80, 60), **exif_kwargs) -> Path:
    img = Image.new("RGB", size, (40, 120, 200))
    exif_bytes = _make_rich_exif(**exif_kwargs)
    icc = _make_icc_profile()
    img.save(path, format="JPEG", quality=95, exif=exif_bytes, icc_profile=icc)
    return path


def _rendered_content_bbox(pdf_path: Path) -> tuple[int, int, int, int]:
    doc = pdfium.PdfDocument(str(pdf_path))
    try:
        assert len(doc) == 1
        page = doc[0]
        try:
            bitmap = page.render(scale=1.0)
            try:
                pil_view = bitmap.to_pil()
                rendered = pil_view.copy() if pil_view.mode == "RGB" else pil_view.convert("RGB")
            finally:
                bitmap.close()
        finally:
            page.close()
    finally:
        doc.close()
    white = Image.new("RGB", rendered.size, (255, 255, 255))
    bbox = ImageChops.difference(rendered, white).getbbox()
    assert bbox is not None
    return bbox


def test_no_forbidden_imports() -> None:
    forbidden = {"piexif", "reportlab", "win32_setctime", "fitz", "pymupdf"}
    pkg_dir = Path(__file__).resolve().parent.parent / "imageconvert"
    for py_file in pkg_dir.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in forbidden, (
                        f"Forbidden import {alias.name!r} in {py_file}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] not in forbidden, (
                    f"Forbidden import from {node.module!r} in {py_file}"
                )
    for mod in forbidden | {"numpy"}:
        assert mod not in sys.modules, f"{mod} should not be imported"


@pytest.mark.parametrize(
    "ext",
    [".jpg", ".jpeg", ".jfif", ".png", ".bmp", ".tiff", ".webp", ".avif", ".heic", ".heif", ".pdf"],
)
def test_convert_from_jpg_to_all_supported_formats(tmp_path: Path, ext: str) -> None:
    src = _create_sample_jpg(tmp_path / "source.jpg")
    dst = tmp_path / f"out{ext}"
    result = ImageConvert.convert(src, dst)
    assert result == str(dst)
    assert dst.exists() and dst.stat().st_size > 0

    if ext == ".pdf":
        info = ImageConvert.get_image_info(dst)
        assert info["format"] == "PDF"
        assert info["page_count"] == 1
        assert info["pdf_metadata"]["title"] == "Test Document"
        assert info["pdf_metadata"]["author"] == "Ricardo"
    else:
        with Image.open(dst) as im:
            assert im.size == (80, 60)


def test_convert_round_trip_pdf_and_raw_error(tmp_path: Path) -> None:
    src = _create_sample_jpg(tmp_path / "source.jpg")
    pdf_path = tmp_path / "doc.pdf"
    ImageConvert.convert(src, pdf_path)

    # PDF -> PDF optimization/save
    pdf_opt = tmp_path / "doc_opt.pdf"
    ImageConvert.convert(pdf_path, pdf_opt)
    assert pdf_opt.exists() and pdf_opt.stat().st_size > 0

    # PDF -> PNG with custom DPI (including asymmetric DPI check)
    out_png = tmp_path / "from_pdf.png"
    ImageConvert.convert(pdf_path, out_png, dpi=(144, 144))
    with Image.open(out_png) as im:
        assert im.width > 1000 and im.height > 1000
        dpi = im.info.get("dpi")
        assert dpi is not None and abs(dpi[0] - 144) < 1 and abs(dpi[1] - 144) < 1

    # Output to .raw raises NotImplementedError even without rawpy installed
    with pytest.raises(NotImplementedError):
        ImageConvert.convert(src, tmp_path / "out.raw")


def test_version_and_convert_creates_parent_dirs(tmp_path: Path) -> None:
    import imageconvert

    assert imageconvert.__version__ == "1.0.0"

    src = _create_sample_jpg(tmp_path / "source.jpg")
    nested_raster = tmp_path / "nested" / "a" / "b" / "out.webp"
    nested_pdf = tmp_path / "nested" / "c" / "d" / "out.pdf"

    ImageConvert.convert(src, nested_raster)
    ImageConvert.convert(src, nested_pdf)

    assert nested_raster.exists() and nested_raster.stat().st_size > 0
    assert nested_pdf.exists() and nested_pdf.stat().st_size > 0


@pytest.mark.parametrize("ext", [".jpg", ".png", ".webp", ".tiff", ".avif", ".heic"])
def test_exif_gps_and_icc_preservation(tmp_path: Path, ext: str) -> None:
    src = _create_sample_jpg(tmp_path / "rich.jpg")
    dst = tmp_path / f"preserved{ext}"
    ImageConvert.convert(src, dst, preserve_metadata=True)

    info = ImageConvert.get_image_info(dst)
    assert info["camera"]["make"] == "Apple"
    assert info["camera"]["model"] == "iPhone 15 Pro"
    assert info["camera"]["exposure"]["exposure_time"] == "1/125s"
    assert info["camera"]["exposure"]["f_number"] == "f/2.8"
    assert info["camera"]["exposure"]["iso"] == 400
    assert info["gps"]["latitude"] < 0
    assert info["gps"]["longitude"] < 0
    assert info["gps"]["altitude"] == pytest.approx(-12.0)

    with Image.open(dst) as im:
        assert bool(im.info.get("icc_profile")), f"Missing ICC profile in {ext}"


@pytest.mark.parametrize("ext", [".jpg", ".png", ".webp", ".tiff", ".avif", ".heic"])
def test_preserve_metadata_false_strips_exif_and_icc(tmp_path: Path, ext: str) -> None:
    src = _create_sample_jpg(tmp_path / "rich.jpg")
    dst = tmp_path / f"stripped{ext}"
    ImageConvert.convert(src, dst, preserve_metadata=False)

    info = ImageConvert.get_image_info(dst)
    assert "camera" not in info
    assert "gps" not in info

    with Image.open(dst) as im:
        assert not im.info.get("icc_profile"), f"ICC profile should be stripped in {ext}"
        assert not im.info.get("exif"), f"EXIF bytes should be stripped in {ext}"


@pytest.mark.parametrize("ext", [".jpg", ".png", ".tiff"])
def test_dpi_written_to_headers(tmp_path: Path, ext: str) -> None:
    src = tmp_path / "base.png"
    Image.new("RGB", (50, 50), (10, 20, 30)).save(src)
    dst = tmp_path / f"dpi_out{ext}"
    ImageConvert.convert(src, dst, dpi=(300, 300))

    with Image.open(dst) as im:
        dpi = im.info.get("dpi")
        assert dpi is not None, f"DPI missing for {ext}"
        assert abs(dpi[0] - 300) < 1 and abs(dpi[1] - 300) < 1


def test_orientation_transposed_when_stripped_or_non_exif(tmp_path: Path) -> None:
    # Stored sideways as 100x60 with Orientation=6 (rotate 90 CW -> upright 60x100)
    src = tmp_path / "portrait_sideways.jpg"
    Image.new("RGB", (100, 60), (200, 50, 50)).save(
        src, format="JPEG", exif=_make_rich_exif(orientation=6)
    )

    bmp_out = tmp_path / "upright.bmp"
    ImageConvert.convert(src, bmp_out, preserve_metadata=True)
    with Image.open(bmp_out) as im:
        assert im.size == (60, 100)

    jpg_stripped = tmp_path / "upright_stripped.jpg"
    ImageConvert.convert(src, jpg_stripped, preserve_metadata=False)
    with Image.open(jpg_stripped) as im:
        assert im.size == (60, 100)
        assert im.getexif().get(ExifTags.Base.Orientation) in (None, 1)

    pdf_out = tmp_path / "upright.pdf"
    ImageConvert.convert(src, pdf_out)
    x0, y0, x1, y1 = _rendered_content_bbox(pdf_out)
    assert (y1 - y0) > (x1 - x0), f"Expected upright portrait bbox, got {(x0, y0, x1, y1)}"

    multi_pdf = tmp_path / "multi_upright.pdf"
    ImageConvert.images_to_pdf([src], multi_pdf, quality=95)
    x0, y0, x1, y1 = _rendered_content_bbox(multi_pdf)
    assert (y1 - y0) > (x1 - x0), f"Expected upright portrait bbox, got {(x0, y0, x1, y1)}"


def test_rgba_alpha_compositing_and_preservation(tmp_path: Path) -> None:
    src = tmp_path / "alpha.png"
    img = Image.new("RGBA", (40, 40), (0, 0, 0, 0))
    img.putpixel((20, 20), (255, 0, 0, 255))
    img.save(src)

    # Transparent -> JPEG should composite onto white background
    jpg_out = tmp_path / "on_white.jpg"
    ImageConvert.convert(src, jpg_out)
    with Image.open(jpg_out) as im:
        assert im.mode == "RGB"
        px = im.getpixel((0, 0))
        assert all(c > 245 for c in px), f"Expected white background, got {px}"

    # Transparent -> WebP, AVIF, HEIC should preserve RGBA alpha channel
    for ext in (".webp", ".avif", ".heic"):
        out = tmp_path / f"keep_alpha{ext}"
        ImageConvert.convert(src, out)
        with Image.open(out) as im:
            assert im.mode == "RGBA", f"Expected RGBA for {ext}, got {im.mode}"
            assert im.getpixel((0, 0))[3] < 10


@pytest.mark.parametrize("ext", [".jpg", ".avif", ".heic", ".pdf"])
def test_timestamp_preservation(tmp_path: Path, ext: str) -> None:
    src = _create_sample_jpg(tmp_path / "ts.jpg")
    old_mtime = 1600000000.0
    old_atime = 1600000100.0
    os.utime(src, (old_atime, old_mtime))

    dst = tmp_path / f"ts_out{ext}"
    ImageConvert.convert(src, dst, preserve_timestamps=True)
    assert abs(os.path.getmtime(dst) - old_mtime) < 1.0


def test_inplace_conversion_jpg_and_pdf(tmp_path: Path) -> None:
    jpg_path = _create_sample_jpg(tmp_path / "inplace.jpg", size=(120, 90))
    ImageConvert.convert(jpg_path, jpg_path, quality=80)
    with Image.open(jpg_path) as im:
        assert im.size == (120, 90)

    pdf_path = tmp_path / "inplace.pdf"
    ImageConvert.convert(jpg_path, pdf_path)
    ImageConvert.convert(pdf_path, pdf_path)
    info = ImageConvert.get_image_info(pdf_path)
    assert info["format"] == "PDF" and info["page_count"] == 1


def test_images_to_pdf_and_pdf_to_images(tmp_path: Path) -> None:
    imgs = []
    for i, color in enumerate([(255, 0, 0), (0, 255, 0), (0, 0, 255)]):
        p = tmp_path / f"img_{i}.jpg"
        Image.new("RGB", (200, 100), color).save(p, format="JPEG", quality=95)
        imgs.append(p)

    # Test fit methods and nested parent creation
    for fit in ("contain", "cover", "stretch"):
        pdf_out = tmp_path / "nested" / f"out_{fit}.pdf"
        res = ImageConvert.images_to_pdf(
            imgs,
            pdf_out,
            page_size="A4",
            fit_method=fit,
            quality=95,
            metadata={"title": "Deck", "author": "Tester", "subject": "QA"},
        )
        assert res == str(pdf_out)
        info = ImageConvert.get_image_info(pdf_out)
        assert info["page_count"] == 3
        assert info["pdf_metadata"]["title"] == "Deck"
        assert info["pdf_info"]["author"] == "Tester"

    # Extract all pages and subset pages=[0, 2] without __pdf_tmp
    all_dir = tmp_path / "pdf_pages_all"
    pages_all = ImageConvert.pdf_to_images(
        tmp_path / "nested" / "out_contain.pdf", all_dir, format=".jpg", dpi=200
    )
    assert len(pages_all) == 3
    assert not (all_dir / "__pdf_tmp").exists()
    with Image.open(pages_all[0]) as im:
        dpi = im.info.get("dpi")
        assert dpi is not None and abs(dpi[0] - 200) < 1 and abs(dpi[1] - 200) < 1

    sub_dir = tmp_path / "pdf_pages_sub"
    pages_sub = ImageConvert.pdf_to_images(
        tmp_path / "nested" / "out_contain.pdf", sub_dir, format="png", dpi=150, pages=[0, 2]
    )
    assert len(pages_sub) == 2
    assert Path(pages_sub[0]).name == "page_0.png"
    assert Path(pages_sub[1]).name == "page_2.png"
    assert not (sub_dir / "__pdf_tmp").exists()

    # Invalid fit_method raises ValueError
    with pytest.raises(ValueError, match="fit_method"):
        ImageConvert.images_to_pdf(imgs, tmp_path / "bad_fit.pdf", fit_method="tile")

    # All corrupt images raise ValueError and leave no partial PDF file on disk
    bad_img = tmp_path / "corrupt.jpg"
    bad_img.write_bytes(b"not a real jpeg")
    bad_pdf = tmp_path / "bad.pdf"
    with pytest.raises(ValueError, match="No images could be processed"):
        ImageConvert.images_to_pdf([bad_img], bad_pdf)
    assert not bad_pdf.exists()


def test_unicode_pdf_metadata_and_grayscale_jpeg_passthrough(tmp_path: Path) -> None:
    gray_jpg = tmp_path / "gray.jpg"
    Image.new("L", (120, 80), 140).save(gray_jpg, format="JPEG", quality=95)

    single_pdf = tmp_path / "gray_single.pdf"
    ImageConvert.convert(gray_jpg, single_pdf, quality=95)
    raw_pdf = single_pdf.read_bytes()
    assert b"/DeviceGray" in raw_pdf
    # Lossless pass-through embeds the original JPEG stream verbatim
    assert gray_jpg.read_bytes() in raw_pdf

    uni_pdf = tmp_path / "unicode.pdf"
    ImageConvert.images_to_pdf(
        [gray_jpg],
        uni_pdf,
        quality=95,
        metadata={"title": "Résumé — Photo", "author": "José (Tester)"},
    )
    raw_uni = uni_pdf.read_bytes()
    assert b"/DeviceGray" in raw_uni
    assert gray_jpg.read_bytes() in raw_uni
    info = ImageConvert.get_image_info(uni_pdf)
    assert info["pdf_metadata"]["title"] == "Résumé — Photo"
    assert info["pdf_metadata"]["author"] == "José (Tester)"


def test_multipage_parallel_pdf_to_images(tmp_path: Path) -> None:
    colors = [
        (255, 0, 0),
        (0, 255, 0),
        (0, 0, 255),
        (255, 255, 0),
        (0, 255, 255),
        (255, 0, 255),
    ]
    srcs = []
    for idx, color in enumerate(colors):
        p = tmp_path / f"color_{idx}.jpg"
        Image.new("RGB", (100, 100), color).save(p, format="JPEG", quality=95)
        srcs.append(p)

    pdf_path = tmp_path / "six_pages.pdf"
    ImageConvert.images_to_pdf(srcs, pdf_path, page_size="A4", fit_method="stretch", quality=95)

    for fmt in (".jpg", ".webp"):
        out_dir = tmp_path / f"pages_{fmt.lstrip('.')}"
        outputs = ImageConvert.pdf_to_images(pdf_path, out_dir, format=fmt, dpi=72)
        assert [Path(p).name for p in outputs] == [f"page_{i}{fmt}" for i in range(6)]
        for idx, (out_path, expected) in enumerate(zip(outputs, colors)):
            with Image.open(out_path) as im:
                px = im.getpixel((im.width // 2, im.height // 2))
                for c_got, c_exp in zip(px, expected):
                    assert abs(c_got - c_exp) < 20, (
                        f"Page {idx} ({fmt}): expected ~{expected}, got {px}"
                    )


def test_get_image_info_edge_cases(tmp_path: Path) -> None:
    # Exposure/FNumber/ISO/Model present WITHOUT Make
    no_make = tmp_path / "no_make.jpg"
    Image.new("RGB", (32, 32)).save(
        no_make,
        format="JPEG",
        exif=_make_rich_exif(
            make=None,
            model="X100VI",
            exposure=IFDRational(1, 500),
            f_number=IFDRational(20, 10),
            iso=160,
        ),
    )
    info = ImageConvert.get_image_info(no_make)
    assert info["camera"]["model"] == "X100VI"
    assert "make" not in info["camera"]
    assert info["camera"]["exposure"] == {
        "exposure_time": "1/500s",
        "f_number": "f/2.0",
        "iso": 160,
    }

    # Zero-denominator rationals do not crash or emit NaN
    zero_den = tmp_path / "zero_den.jpg"
    Image.new("RGB", (32, 32)).save(
        zero_den,
        format="JPEG",
        exif=_make_rich_exif(
            exposure=IFDRational(0, 0),
            f_number=IFDRational(1, 0),
            lat=(IFDRational(0, 0), IFDRational(0, 1), IFDRational(0, 1)),
            alt=IFDRational(0, 0),
            lon_ref="W\x00",
            alt_ref=b"\x01",
        ),
    )
    z_info = ImageConvert.get_image_info(zero_den)
    exp = z_info.get("camera", {}).get("exposure", {})
    assert "exposure_time" not in exp
    assert "f_number" not in exp
    assert "latitude" not in z_info.get("gps", {})
    assert "altitude" not in z_info.get("gps", {})
    assert z_info["gps"]["longitude"] < 0


def test_raw_get_image_info_skips_postprocess(tmp_path: Path) -> None:
    raw_file = tmp_path / "sample.raw"
    raw_file.write_bytes(b"fake raw bytes")

    class _FakeRgbArray:
        shape = (16, 20, 3)

        @staticmethod
        def tobytes() -> bytes:
            return bytes([80, 120, 160] * (16 * 20))

    mock_raw = MagicMock()
    mock_raw.sizes.width = 6000
    mock_raw.sizes.height = 4000
    mock_raw.metadata = {"camera": "mock"}
    mock_raw.__enter__.return_value = mock_raw
    mock_raw.__exit__.return_value = False
    mock_raw.postprocess.return_value = _FakeRgbArray()

    fake_rawpy = types.SimpleNamespace(imread=MagicMock(return_value=mock_raw))
    with patch.dict(sys.modules, {"rawpy": fake_rawpy}):
        info = ImageConvert.get_image_info(raw_file)
        assert info["width"] == 6000 and info["height"] == 4000
        assert info["format"] == "RAW"
        mock_raw.postprocess.assert_not_called()

        out_jpg = tmp_path / "from_raw.jpg"
        ImageConvert.convert(raw_file, out_jpg)
        mock_raw.postprocess.assert_called_once()
        with Image.open(out_jpg) as im:
            assert im.size == (20, 16)


def test_raw_optional_missing_errors(tmp_path: Path) -> None:
    raw_file = tmp_path / "sample.raw"
    raw_file.write_bytes(b"fake raw bytes")
    jpg_file = _create_sample_jpg(tmp_path / "src.jpg")

    with patch.dict(sys.modules, {"rawpy": None}):
        assert not ImageConvert.is_supported_format(raw_file)
        with pytest.raises(RuntimeError, match=r"imageconvert\[raw\]"):
            ImageConvert.convert(raw_file, tmp_path / "out.jpg")
        with pytest.raises(RuntimeError, match=r"imageconvert\[raw\]"):
            ImageConvert.get_image_info(raw_file)
        with pytest.raises(NotImplementedError):
            ImageConvert.convert(jpg_file, tmp_path / "out.raw")


def test_batch_convert_sequential_parallel_streaming_and_edge_cases(tmp_path: Path) -> None:
    in_dir = tmp_path / "in"
    sub_dir = in_dir / "sub"
    sub_dir.mkdir(parents=True)
    nested_out = in_dir / "out_nested"

    for i in range(4):
        Image.new("RGB", (40, 30), (i * 50, 80, 120)).save(in_dir / f"img_{i}.png")
    Image.new("RGB", (40, 30), (10, 20, 30)).save(sub_dir / "nested.png")

    # Output format without leading dot + nested output_dir excluded during recursion
    events: list[tuple[Path, Path, Exception | None]] = []
    results = ImageConvert.batch_convert(
        in_dir,
        nested_out,
        output_format="WEBP",
        recursive=True,
        workers=4,
        progress_callback=lambda inp, out, err: events.append((inp, out, err)),
    )
    assert isinstance(results, list)
    assert len(results) == 5
    assert len(events) == 5 and all(e[2] is None for e in events)

    # Second run with skip_existing=True skips all 5 unchanged files
    skipped = ImageConvert.batch_convert(
        in_dir, nested_out, output_format=".webp", recursive=True, skip_existing=True
    )
    assert skipped == []

    # Touch one source forward -> only that one is re-converted
    target_src = in_dir / "img_0.png"
    future_ts = time.time() + 10.0
    os.utime(target_src, (future_ts, future_ts))
    reconv = ImageConvert.batch_convert(
        in_dir,
        nested_out,
        output_format=".webp",
        recursive=True,
        skip_existing=True,
        preserve_timestamps=False,
    )
    assert len(reconv) == 1
    assert Path(reconv[0]).name == "img_0.webp"

    # Streaming parallel generator + sequential
    out_stream = tmp_path / "stream_out"
    gen = ImageConvert.batch_convert(
        in_dir, out_stream, output_format=".jpg", recursive=False, workers=4, stream=True
    )
    assert hasattr(gen, "__next__")
    streamed = list(gen)
    assert len(streamed) == 4

    # Colliding stems: a.jpg + a.png -> a.webp (only one emitted, no race)
    collide_in = tmp_path / "collide_in"
    collide_out = tmp_path / "collide_out"
    collide_in.mkdir()
    Image.new("RGB", (20, 20), (255, 0, 0)).save(collide_in / "same.jpg")
    Image.new("RGB", (20, 20), (0, 255, 0)).save(collide_in / "same.png")
    collided = ImageConvert.batch_convert(collide_in, collide_out, output_format=".webp", workers=2)
    assert len(collided) == 1
    assert Path(collided[0]).name == "same.webp"

    # Invalid workers / quality
    with pytest.raises(ValueError, match="workers"):
        ImageConvert.batch_convert(in_dir, out_stream, workers=0)
    with pytest.raises(ValueError, match="quality"):
        ImageConvert.batch_convert(in_dir, out_stream, quality=0)
