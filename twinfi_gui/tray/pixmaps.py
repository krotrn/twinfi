"""The tray icon as ``IconPixmap`` pictures, for panels that can't look the icon up by name."""

from __future__ import annotations

from typing import List, Sequence, Tuple

from gi.repository import GLib

# One IconPixmap entry: (width, height, ARGB32 bytes in network byte order).
Pixmap = Tuple[int, int, bytes]


def svg_pixmaps(svg: bytes, sizes: Sequence[int] = (16, 22, 24, 32, 48)) -> List[Pixmap]:
    """``IconPixmap`` renderings of ``svg`` (ARGB32, network byte order).

    The fallback for trays whose icon theme lacks ``IconName``, and the only
    picture when the icons aren't installed; [] when SVG can't be rendered here.
    """
    try:
        import gi

        gi.require_version("GdkPixbuf", "2.0")
        from gi.repository import GdkPixbuf
    except (ImportError, ValueError):
        return []
    pixmaps: List[Pixmap] = []
    for size in sizes:
        try:
            loader = GdkPixbuf.PixbufLoader.new_with_type("svg")
            loader.set_size(size, size)
            loader.write(svg)
            loader.close()
            rendered = loader.get_pixbuf()
            pixbuf = rendered.add_alpha(False, 0, 0, 0) if rendered is not None else None
        except GLib.Error:
            return []
        if pixbuf is None:
            return []
        width, height, stride = pixbuf.get_width(), pixbuf.get_height(), pixbuf.get_rowstride()
        pixels = pixbuf.get_pixels()
        rgba = b"".join(pixels[y * stride : y * stride + width * 4] for y in range(height))
        argb = bytearray(len(rgba))
        argb[0::4], argb[1::4], argb[2::4], argb[3::4] = rgba[3::4], rgba[0::4], rgba[1::4], rgba[2::4]
        pixmaps.append((width, height, bytes(argb)))
    return pixmaps
