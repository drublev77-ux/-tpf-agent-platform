#!/usr/bin/env python3
"""Responsive WebP variants of the brand images, generated from the JPEG masters.

The pages reference these in <img srcset> and in the hero's <link rel="preload" imagesrcset>,
and the API serves them from src/tpf/site (see SITE_ASSETS in tpf/api/main.py). Run this after
replacing a master image, and commit the results next to it:

    python scripts/build_brand_images.py        # needs Pillow
"""
from __future__ import annotations

from pathlib import Path

from PIL import Image

SITE = Path(__file__).resolve().parent.parent / "src" / "tpf" / "site"

# master -> the widths the pages reference
VARIANTS = {
    "brand-hero.jpg": (480, 768, 1280),
    "brand-mark.jpg": (104, 160),
    "brand.jpg": (480, 960, 1280),
}


def main() -> None:
    for master, widths in VARIANTS.items():
        img = Image.open(SITE / master).convert("RGB")
        stem = master.removesuffix(".jpg")
        for width in widths:
            if width > img.width:
                continue                        # never upscale
            height = round(img.height * width / img.width)
            resized = img.resize((width, height), Image.LANCZOS) if width < img.width else img
            out = SITE / f"{stem}-{width}.webp"
            resized.save(out, "WEBP", quality=82, method=6)
            print(f"{out.name}: {width}x{height}, {out.stat().st_size} bytes")


if __name__ == "__main__":
    main()
