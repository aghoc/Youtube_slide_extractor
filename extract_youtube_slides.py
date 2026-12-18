#!/usr/bin/env python3
"""Extract likely slide images from a YouTube presentation video.

Requires:
  - yt-dlp
  - ffmpeg

The script streams one YouTube video, samples frames at a fixed interval,
removes near-duplicate frames with a simple perceptual hash, and writes a
JPEG-backed PDF for quick review.
"""

from __future__ import annotations

import argparse
import math
import shutil
import struct
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO, Iterator


def require_tool(name: str) -> None:
    if shutil.which(name) is None:
        raise SystemExit(f"Missing required tool: {name}")


def download_video(url: str, work_dir: Path, height: int) -> Path:
    result = subprocess.run([
        "yt-dlp", "--no-playlist", "--abort-on-unavailable-fragments",
        "-f", f"bv*[height<={height}]+ba/b[height<={height}]/best",
        "--merge-output-format", "mp4", "--print", "after_move:filepath",
        "-o", str(work_dir / "source.%(ext)s"), "--", url,
    ], check=True, text=True, stdout=subprocess.PIPE)
    return Path(result.stdout.strip())


class StreamError(Exception):
    pass


@contextmanager
def pipe_output(cmd: list[str], stdin: BinaryIO | None = None) -> Iterator[BinaryIO]:
    # Inherit stderr so neither producer can block on an unread error pipe.
    with subprocess.Popen(cmd, stdin=stdin, stdout=subprocess.PIPE) as proc:
        if stdin is not None:
            stdin.close()  # Only the child should retain the read end.
        try:
            yield proc.stdout
            if proc.wait():
                raise StreamError(f"{cmd[0]} exited with status {proc.returncode}")
        finally:
            if proc.poll() is None:
                proc.kill()


def jpeg_frames(stream: BinaryIO) -> Iterator[bytes]:
    # FFmpeg's mpjpeg muxer prefixes each JPEG with its exact byte count.
    while line := stream.readline():
        if not line.lower().startswith(b"content-length:"):
            continue
        length = int(line.split(b":", 1)[1])
        if stream.readline().strip():
            raise StreamError("Unexpected MJPEG header")
        frame = stream.read(length)
        if len(frame) != length:
            raise StreamError("Incomplete JPEG frame")
        yield frame


def slide_hash(frame: bytes, size: int, brightness: float, stddev: float) -> int | None:
    pixels = subprocess.run([
        "ffmpeg", "-v", "error", "-f", "mjpeg", "-i", "pipe:0",
        "-vf", f"scale={size}:{size},format=gray",
        "-frames:v", "1", "-f", "rawvideo", "pipe:1",
    ], input=frame, stdout=subprocess.PIPE, check=True).stdout
    if len(pixels) != size * size:
        raise StreamError("Incomplete grayscale frame")
    avg = sum(pixels) / len(pixels)
    if avg >= brightness:
        variance = sum((pixel - avg) ** 2 for pixel in pixels) / len(pixels)
        if variance ** 0.5 <= stddev:
            return None
    return sum(1 << idx for idx, pixel in enumerate(pixels) if pixel >= avg)


def extract_slides(args: argparse.Namespace, dest: Path, *,
                   stream: BinaryIO | None = None, video: Path | None = None) -> list[Path]:
    cmd = [
        "ffmpeg", "-v", "error", "-xerror", "-i", str(video) if video else "pipe:0",
        "-map", "0:v:0", "-an", "-vf", f"fps=1/{args.sample_interval},scale={args.width}:-2",
        "-q:v", "2", "-f", "mpjpeg", "pipe:1",
    ]
    kept = []
    last_hash = None
    with pipe_output(cmd, stream) as output:
        for frame in jpeg_frames(output):
            current = slide_hash(frame, args.hash_size, args.blank_brightness, args.blank_stddev)
            if current is None:
                continue
            if last_hash is not None and (last_hash ^ current).bit_count() <= args.dedupe_distance:
                continue
            path = dest / f"slide_{len(kept) + 1:03d}.jpg"
            path.write_bytes(frame)
            kept.append(path)
            last_hash = current
    return kept


def process_video(args: argparse.Namespace, dest: Path) -> list[Path]:
    if not args.keep_video:
        cmd = [
            "yt-dlp", "--no-playlist", "--abort-on-unavailable-fragments",
            "-f", f"bv[height<={args.height}]/b[height<={args.height}]/bv/b",
            "-o", "-", "--", args.url,
        ]
        try:
            with pipe_output(cmd) as stream:
                return extract_slides(args, dest, stream=stream)
        except StreamError as exc:
            print(f"Streaming failed ({exc}). Retrying from a file.", file=sys.stderr)
            for path in dest.glob("slide_*.jpg"):
                path.unlink()

    video = download_video(args.url, dest, args.height)
    slides = extract_slides(args, dest, video=video)
    if args.keep_video:
        work = Path(args.out) / "work"
        work.mkdir(exist_ok=True)
        video.replace(work / video.name)
    return slides


def jpeg_size(path: Path) -> tuple[int, int]:
    data = path.read_bytes()
    idx = 2
    while idx < len(data):
        if data[idx] != 0xFF:
            idx += 1
            continue
        marker = data[idx + 1]
        idx += 2
        if marker in {0xD8, 0xD9}:
            continue
        length = struct.unpack(">H", data[idx : idx + 2])[0]
        if marker in {
            0xC0,
            0xC1,
            0xC2,
            0xC3,
            0xC5,
            0xC6,
            0xC7,
            0xC9,
            0xCA,
            0xCB,
            0xCD,
            0xCE,
            0xCF,
        }:
            height, width = struct.unpack(">HH", data[idx + 3 : idx + 7])
            return width, height
        idx += length
    raise ValueError(f"Could not read JPEG dimensions: {path}")


def write_pdf(images: list[Path], pdf_path: Path) -> None:
    if not images:
        raise SystemExit("No slides were extracted.")

    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    objects: list[bytes] = []
    pages: list[int] = []

    catalog_id = 1
    pages_id = 2
    next_id = 3

    for image_path in images:
        image_data = image_path.read_bytes()
        width, height = jpeg_size(image_path)
        image_id = next_id
        content_id = next_id + 1
        page_id = next_id + 2
        next_id += 3

        image_obj = (
            f"<< /Type /XObject /Subtype /Image /Width {width} /Height {height} "
            f"/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode "
            f"/Length {len(image_data)} >>\nstream\n"
        ).encode("ascii") + image_data + b"\nendstream"
        objects.append(image_obj)

        content = f"q {width} 0 0 {height} 0 0 cm /Im0 Do Q".encode("ascii")
        content_obj = (
            f"<< /Length {len(content)} >>\nstream\n".encode("ascii")
            + content
            + b"\nendstream"
        )
        objects.append(content_obj)

        page_obj = (
            f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 {width} {height}] "
            f"/Resources << /XObject << /Im0 {image_id} 0 R >> >> "
            f"/Contents {content_id} 0 R >>"
        ).encode("ascii")
        objects.append(page_obj)
        pages.append(page_id)

    kids = " ".join(f"{page_id} 0 R" for page_id in pages)
    page_tree = f"<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>".encode("ascii")
    catalog = f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode("ascii")

    ordered = [catalog, page_tree] + objects
    offsets: list[int] = []
    with pdf_path.open("wb") as pdf:
        pdf.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        for obj_id, obj in enumerate(ordered, start=1):
            offsets.append(pdf.tell())
            pdf.write(f"{obj_id} 0 obj\n".encode("ascii"))
            pdf.write(obj)
            pdf.write(b"\nendobj\n")

        xref = pdf.tell()
        pdf.write(f"xref\n0 {len(ordered) + 1}\n".encode("ascii"))
        pdf.write(b"0000000000 65535 f \n")
        for offset in offsets:
            pdf.write(f"{offset:010d} 00000 n \n".encode("ascii"))
        pdf.write(
            (
                f"trailer\n<< /Size {len(ordered) + 1} /Root {catalog_id} 0 R >>\n"
                f"startxref\n{xref}\n%%EOF\n"
            ).encode("ascii")
        )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("url")
    parser.add_argument("--out", default="output/youtube_slides")
    parser.add_argument("--height", type=int, default=720)
    parser.add_argument("--width", type=int, default=1280)
    parser.add_argument("--sample-interval", type=float, default=1.0)
    parser.add_argument("--dedupe-distance", type=int, default=7)
    parser.add_argument("--hash-size", type=int, default=16)
    parser.add_argument("--blank-brightness", type=float, default=238.0)
    parser.add_argument("--blank-stddev", type=float, default=12.0)
    parser.add_argument("--keep-video", action="store_true")
    args = parser.parse_args()

    require_tool("yt-dlp")
    require_tool("ffmpeg")

    out_dir = Path(args.out)
    if not math.isfinite(args.sample_interval) or args.sample_interval <= 0:
        parser.error("--sample-interval must be positive and finite")
    if min(args.width, args.height, args.hash_size) <= 0:
        parser.error("--width, --height and --hash-size must be positive")

    slides_dir = out_dir / "slides"
    pdf_path = out_dir / "slides_reference.pdf"
    out_dir.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=out_dir) as tmp:
        dest = Path(tmp)
        slides = process_video(args, dest)
        write_pdf(slides, dest / pdf_path.name)

        slides_dir.mkdir(exist_ok=True)
        names = {slide.name for slide in slides}
        for slide in slides:
            slide.replace(slides_dir / slide.name)
        for old in slides_dir.glob("slide_*.jpg"):
            if old.name not in names and old.stem[6:].isdigit():
                old.unlink()
        (dest / pdf_path.name).replace(pdf_path)

    print()
    print(f"Extracted slides: {len(slides)}")
    print(f"Images: {slides_dir}")
    print(f"PDF: {pdf_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
