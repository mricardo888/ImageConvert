"""
ImageConvert - A Python library for converting between different image formats.

This module provides functionality to convert between various image formats while
preserving metadata like EXIF information and file timestamps.

AVIF support is provided natively via Pillow 11.3.0 or higher.
"""

from .imageconvert import ImageConvert

__version__ = "1.0.0"
__all__ = ["ImageConvert"]
