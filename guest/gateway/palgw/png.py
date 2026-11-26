"""Minimal PNG encoder for RGB framebuffers and integer box-filter downscaler.

Standard library only (zlib, struct). Uses PNG filter type 0 (None) so
screenshots stay compact and fast without external imaging libraries.
"""

import math
import struct
import zlib

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _chunk(chunk_type, data):
    """Pack one PNG chunk with big-endian length and CRC-32."""
    body = chunk_type + data
    crc = zlib.crc32(body) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + body + struct.pack(">I", crc)


def _validate_rgb(width, height, rgb):
    if isinstance(width, bool) or not isinstance(width, int) or width <= 0:
        raise ValueError("width must be a positive integer")
    if isinstance(height, bool) or not isinstance(height, int) or height <= 0:
        raise ValueError("height must be a positive integer")
    expected = width * height * 3
    if len(rgb) != expected:
        raise ValueError("RGB buffer length %d does not match %dx%dx3 (%d)" % (len(rgb), width, height, expected))


def encode_rgb(width, height, rgb):
    """Encode an RGB24 buffer (row-major, 3 bytes per pixel) into a PNG byte string."""
    _validate_rgb(width, height, rgb)
    stride = width * 3
    src = memoryview(rgb)
    raw = bytearray((stride + 1) * height)
    dst = memoryview(raw)
    for y in range(height):
        pos = y * (stride + 1)
        raw[pos] = 0  # filter type 0: None
        dst[pos + 1 : pos + 1 + stride] = src[y * stride : (y + 1) * stride]
    ihdr = _chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
    idat = _chunk(b"IDAT", zlib.compress(raw, level=6))
    iend = _chunk(b"IEND", b"")
    return PNG_SIGNATURE + ihdr + idat + iend


def _box_filter(width, height, rgb, out_w, out_h):
    """Downscale an RGB24 image to (out_w, out_h) by integer box averaging."""
    stride = width * 3
    out = bytearray(out_w * out_h * 3)
    x_ranges = [
        (ox * width // out_w, max(ox * width // out_w + 1, (ox + 1) * width // out_w))
        for ox in range(out_w)
    ]
    y_ranges = [
        (oy * height // out_h, max(oy * height // out_h + 1, (oy + 1) * height // out_h))
        for oy in range(out_h)
    ]
    dst_idx = 0
    for y0, y1 in y_ranges:
        row_offsets = [y * stride for y in range(y0, y1)]
        dy = y1 - y0
        for x0, x1 in x_ranges:
            count = dy * (x1 - x0)
            r_sum = 0
            g_sum = 0
            b_sum = 0
            x_start = x0 * 3
            x_end = x1 * 3
            for row_off in row_offsets:
                for p in range(row_off + x_start, row_off + x_end, 3):
                    r_sum += rgb[p]
                    g_sum += rgb[p + 1]
                    b_sum += rgb[p + 2]
            out[dst_idx] = r_sum // count
            out[dst_idx + 1] = g_sum // count
            out[dst_idx + 2] = b_sum // count
            dst_idx += 3
    return out_w, out_h, bytes(out)


def resize_rgb(width, height, rgb, out_w, out_h):
    """Downscale an RGB24 buffer to exactly (out_w, out_h), each at most the source size, by box averaging."""
    _validate_rgb(width, height, rgb)
    if not (1 <= out_w <= width and 1 <= out_h <= height):
        raise ValueError("target size must be between 1 and the source size")
    if (out_w, out_h) == (width, height):
        return width, height, bytes(rgb)
    return _box_filter(width, height, rgb, out_w, out_h)


def downscale_rgb(width, height, rgb, factor):
    """Downscale an RGB24 buffer by an integer factor >= 1 using a box filter."""
    _validate_rgb(width, height, rgb)
    if isinstance(factor, bool) or not isinstance(factor, int) or factor < 1:
        raise ValueError("factor must be an integer >= 1")
    if factor == 1:
        return width, height, bytes(rgb)
    out_w = max(1, width // factor)
    out_h = max(1, height // factor)
    return _box_filter(width, height, rgb, out_w, out_h)


def scale_rgb(width, height, rgb, scale):
    """Downscale an RGB24 buffer by a scale ratio in (0, 1] using box filtering."""
    _validate_rgb(width, height, rgb)
    if isinstance(scale, bool) or not isinstance(scale, (int, float)) or not math.isfinite(scale):
        raise ValueError("scale must be a finite number in (0, 1]")
    if scale <= 0 or scale > 1:
        raise ValueError("scale must be in (0, 1]")
    if scale == 1:
        return width, height, bytes(rgb)
    inv = 1.0 / scale
    nearest = round(inv)
    if nearest >= 2 and abs(inv - nearest) < 1e-6:
        return downscale_rgb(width, height, rgb, nearest)
    out_w = max(1, round(width * scale))
    out_h = max(1, round(height * scale))
    return _box_filter(width, height, rgb, out_w, out_h)
