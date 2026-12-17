"""Local Moect voice recognition and OCR. Only prepare_models() uses the network.

Use MediaReader(library) as a context manager, in one thread per reader.
Optional library settings:

* media_map is a Moect JSON/JSONL export, a JSON list / JSONL mapping file,
  or an in-memory list of {session_id, message_id, kind, path[, ts, wxid]}.
  Use string server IDs. File paths are relative to media_export_dir or the
  manifest's parent. Only an inline list without a directory accepts absolute
  media paths. Scope maps to the current account.
* media_export_dir may also contain media-map.json or media-map.jsonl, or
  <sha256(session_id in UTF-8)>/<kind>/<message_id>.<extension>.

CPython 3.11 x64: sherpa-onnx==2.0.4, pysilk-mod==1.6.4,
opuslib-next-bundled==0.1.1, and version 3.2.1
of winrt-Windows.{Foundation,Foundation.Collections,Globalization,
Graphics.Imaging,Media.Ocr,Storage.Streams}. OCR uses installed Windows languages.
"""

from __future__ import annotations

import hashlib
import io
import os
import re
import sqlite3
import struct
import tempfile
import warnings
import wave
from array import array
from http.client import HTTPException
from importlib import import_module
from importlib.util import find_spec
from pathlib import Path

from media_sources import MediaError, MediaSource, local_path

_REPO = "csukuangfj/sherpa-onnx-streaming-zipformer-small-ctc-zh-int8-2025-04-01"
_REVISION = "763e4e5169ede1a08c65ee03b20ee6adb797ad0a"
MODEL_ID = "zipformer-small-ctc-zh-int8-" + _REVISION[:8]
_FILES = {
    "model.int8.onnx": (26342340, "68c9c943840f7d9cf3e8a4970ba50f404feb5277f611fa82b7e72267786fa84a"),
    "tokens.txt": (13366, "6fed8c6c248516f38e7faa19404b57413e8ce259f1cbc1fa4aebc86eac32fdfd"),
}
_ENGINES = {"voice": "sherpa-onnx/" + MODEL_ID, "image": "windows-ocr"}
_RATE = 16000
_SECONDS = 120
_SILK = b"#!SILK_V3"
_OPUS = b"#!OPUS_RAW_V1"


def _model_dir():
    base = os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share"
    return local_path(Path(base) / "MoectMCP" / "models" / MODEL_ID)


def _verified(path, name):
    size, sha = _FILES[name]
    try:
        if local_path(path).stat().st_size != size:
            return False
        with path.open("rb") as f:
            return hashlib.file_digest(f, "sha256").hexdigest() == sha
    except (MediaError, OSError):
        return False


def _languages():
    try:
        for module in (
            "foundation",
            "foundation.collections",
            "globalization",
            "graphics.imaging",
            "storage.streams",
        ):
            import_module("winrt.windows." + module)
        from winrt.windows.media.ocr import OcrEngine

        # Enumerating locally installed languages does not construct an engine.
        tags = [lang.language_tag for lang in OcrEngine.available_recognizer_languages]
        return sorted(
            tags,
            key=lambda t: (
                not t.startswith(("zh-Hans", "zh-CN")),
                not t.startswith("zh"),
                not t.startswith("en"),
                t,
            ),
        )
    except (ImportError, OSError, RuntimeError, ValueError, AttributeError):
        return []


def readiness() -> dict:
    """Inspect the installed runtimes and hashes, without loading ASR or OCR."""
    try:
        folder = _model_dir()
        invalid = [name for name in _FILES if not _verified(folder / name, name)]
    except (MediaError, OSError):
        invalid = list(_FILES)
    missing = [
        pkg
        for module, pkg in (
            ("sherpa_onnx", "sherpa-onnx"),
            ("pysilk", "pysilk-mod"),
            ("opuslib_next", "opuslib-next-bundled"),
        )
        if find_spec(module) is None
    ]
    languages = _languages()
    voice = {
        "ready": not invalid and not missing,
        "engine": _ENGINES["voice"],
        "model": MODEL_ID,
        "silk": "pysilk-mod" not in missing,
        "opus": "opuslib-next-bundled" not in missing,
        "invalid_files": invalid,
        "missing_packages": missing,
    }
    image = {
        "ready": bool(languages),
        "engine": _ENGINES["image"],
        "languages": languages,
        "chinese": any(t.startswith("zh") for t in languages),
    }
    return {"ready": voice["ready"] and image["ready"], "voice": voice, "image": image}


def _download(folder, name):
    from urllib.request import urlopen

    url = f"https://huggingface.co/{_REPO}/resolve/{_REVISION}/{name}"
    with tempfile.NamedTemporaryFile(dir=folder, suffix=".part", delete=False) as f:
        part = Path(f.name)
    try:
        with urlopen(url, timeout=45) as response, part.open("wb") as dst:
            while data := response.read(256 << 10):
                if dst.tell() + len(data) > _FILES[name][0]:
                    raise ValueError
                dst.write(data)
        if not _verified(part, name):
            raise ValueError
        part.replace(folder / name)
    finally:
        part.unlink(missing_ok=True)


def prepare_models() -> dict:
    """Explicit installer. Publish each pinned file only after SHA-256 verification."""
    downloaded = []
    try:
        folder = _model_dir()
        folder.mkdir(parents=True, exist_ok=True)
        for name in _FILES:
            if not _verified(folder / name, name):
                _download(folder, name)
                downloaded.append(name)
    except (OSError, ValueError, HTTPException, MediaError):
        # Do not leak proxy details, signed URLs, or local paths to the caller.
        raise RuntimeError("本地中文语音模型下载或校验失败。") from None
    return {**readiness(), "downloaded": downloaded}


def _packets(data):
    """Validate Tencent and ordinary SILK v3 framing before calling the SDK."""
    payload = data.removeprefix(b"\x02").removeprefix(_SILK)
    starts = [0]
    if payload.startswith(b"\r\n"):
        starts.append(2)
    elif payload.startswith(b"\n"):
        starts.append(1)
    for pos in starts:
        packets = []
        for _ in range(_SECONDS * 50 + 1):
            tail = len(payload) - pos
            if (
                tail == 0
                or payload[pos : pos + 2] == b"\xff\xff"
                or (packets and tail <= 256 and not any(payload[pos:]))
            ):
                if packets:
                    return packets
                break
            if tail < 2:
                break
            (length,) = struct.unpack_from("<h", payload, pos)
            end = pos + 2 + length
            if not 0 <= length <= 1250 or end > len(payload):
                break
            if length:
                # Omit lost packets. Some native decoders fail on zero lengths.
                packets.append(payload[pos:end])
            pos = end
    raise MediaError("unsupported", "invalid_silk_packets")


def _opus_pcm(data):
    """WeChat OPUS_RAW_V1: rate index, channels, reserved, then LE16-sized packets.

    Framing reference: https://github.com/Tencent/openclaw-weixin/issues/404
    """
    if len(data) < 16 or data[13] > 4 or data[14] not in (1, 2) or data[15] != 0:
        raise MediaError("unsupported", "invalid_opus_header")
    try:
        import opuslib_next as opus
    except (ImportError, OSError, RuntimeError):
        raise MediaError("unavailable", "opus_decoder_unavailable") from None

    # libopus can directly produce 16 kHz mono even for 48 kHz stereo input.
    decoder = opus.Decoder(_RATE, 1)
    output = bytearray()
    pos, previous = 16, _RATE // 50
    received = False
    while pos < len(data):
        if pos + 2 > len(data):
            raise MediaError("unsupported", "truncated_opus_packet")
        (size,) = struct.unpack_from("<H", data, pos)
        pos += 2
        if size > 8192 or pos + size > len(data):
            raise MediaError("unsupported", "invalid_opus_packet")
        # A zero size requests packet-loss concealment for the previous frame
        # duration. A normal packet may contain up to 120 ms of Opus audio.
        try:
            frame = decoder.decode(data[pos : pos + size], _RATE * 120 // 1000 if size else previous)
        except opus.OpusError:
            raise MediaError("failed", "opus_decode_failed") from None
        if not frame or len(output) + len(frame) > _SECONDS * _RATE * 2:
            raise MediaError("unsupported", "invalid_opus_duration")
        output.extend(frame)
        previous = len(frame) // 2
        received |= bool(size)
        pos += size
    return bytes(output) if received else b""


def _pcm(data):
    if data.startswith(_OPUS):
        return _opus_pcm(data)
    if data.startswith((_SILK, b"\x02" + _SILK)):
        packets = _packets(data)
        try:
            from pysilk import decode
        except (ImportError, OSError, RuntimeError):
            raise MediaError("unavailable", "silk_decoder_unavailable") from None
        # The SDK preloads two packets. Trim its extra frame for a single packet.
        stream = b"\x02" + _SILK + b"".join(packets * 2 if len(packets) == 1 else packets)
        pcm = decode(stream + b"\xff\xff", sample_rate=_RATE)
        if len(packets) == 1:
            pcm = pcm[: len(pcm) // 2]
        if not pcm or len(pcm) % 2 or len(pcm) > _SECONDS * _RATE * 2:
            raise MediaError("failed", "silk_decode_failed")
        return pcm
    if not (data.startswith(b"RIFF") and data[8:12] == b"WAVE"):
        raise MediaError("unsupported", "unsupported_audio")
    # Moect previews are usually 24 kHz PCM. Convert in memory on CPython 3.11.
    with wave.open(io.BytesIO(data), "rb") as wav:
        width, channels, rate = wav.getsampwidth(), wav.getnchannels(), wav.getframerate()
        frames = wav.getnframes()
        if channels not in (1, 2) or not 8000 <= rate <= 48000 or frames > rate * _SECONDS:
            raise MediaError("unsupported", "unsupported_wav")
        pcm = wav.readframes(frames)
        if len(pcm) != frames * width * channels:
            raise MediaError("failed", "incomplete_wav")
    if (width, channels, rate) == (2, 1, _RATE):
        return pcm
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="'audioop' is deprecated", category=DeprecationWarning)
        import audioop
    if width == 1:
        pcm = audioop.bias(pcm, 1, -128)
    if width != 2:
        pcm = audioop.lin2lin(pcm, width, 2)
    if channels == 2:
        pcm = audioop.tomono(pcm, 2, 0.5, 0.5)
    if rate != _RATE:
        pcm, _ = audioop.ratecv(pcm, 2, 1, rate, _RATE, None)
    return pcm


def _load_asr():
    folder = _model_dir()
    if not all(_verified(folder / name, name) for name in _FILES):
        raise MediaError("unavailable", "asr_model_missing_or_invalid")
    try:
        from sherpa_onnx import OnlineRecognizer

        return OnlineRecognizer.from_zipformer2_ctc(
            tokens=str(folder / "tokens.txt"),
            model=str(folder / "model.int8.onnx"),
            num_threads=1,
            provider="cpu",
            sample_rate=_RATE,
        )
    except (ImportError, OSError, RuntimeError, ValueError, AttributeError, AssertionError):
        raise MediaError("unavailable", "asr_runtime_unavailable") from None


def _transcribe(model, pcm):
    stream = model.create_stream()
    samples = memoryview(pcm).cast("h")
    for start in range(0, len(samples), _RATE):
        chunk = array("f", (s / 32768 for s in samples[start : start + _RATE]))
        stream.accept_waveform(_RATE, chunk)
        while model.is_ready(stream):
            model.decode_stream(stream)
    # Feed 700 ms of right context so the final streaming chunk is decoded.
    stream.accept_waveform(_RATE, array("f", [0]) * (_RATE * 7 // 10))
    stream.input_finished()
    while model.is_ready(stream):
        model.decode_stream(stream)
    return model.get_result(stream).strip()


def _load_ocr():
    tags = _languages()
    if tags:
        from winrt.windows.globalization import Language
        from winrt.windows.media.ocr import OcrEngine

        engine = OcrEngine.try_create_from_language(Language(tags[0]))
        if engine is not None:
            return engine
    raise MediaError("unavailable", "windows_ocr_unavailable")


def _ocr(engine, data):
    from winrt.windows.graphics.imaging import (
        BitmapAlphaMode,
        BitmapDecoder,
        BitmapPixelFormat,
        BitmapTransform,
        ColorManagementMode,
        ExifOrientationMode,
    )
    from winrt.windows.storage.streams import DataWriter, InMemoryRandomAccessStream

    with InMemoryRandomAccessStream() as stream:
        with DataWriter(stream) as writer:
            writer.write_bytes(data)
            writer.store_async().get()
            writer.detach_stream()
        stream.seek(0)
        decoder = BitmapDecoder.create_async(stream).get()
        w, h = decoder.pixel_width, decoder.pixel_height
        if not w or not h or w * h > 24_000_000:
            raise MediaError("unsupported", "unsupported_image_size")
        transform = BitmapTransform()
        scale = min(1, type(engine).max_image_dimension / max(w, h), (4_000_000 / (w * h)) ** 0.5)
        if scale < 1:
            transform.scaled_width, transform.scaled_height = max(1, int(w * scale)), max(1, int(h * scale))
        with decoder.get_software_bitmap_transformed_async(
            BitmapPixelFormat.BGRA8,
            BitmapAlphaMode.PREMULTIPLIED,
            transform,
            ExifOrientationMode.RESPECT_EXIF_ORIENTATION,
            ColorManagementMode.DO_NOT_COLOR_MANAGE,
        ).get() as bitmap:
            result = engine.recognize_async(bitmap).get()
    # Windows inserts a space between individual Chinese glyphs.
    return "\n".join(
        re.sub(r"(?<=[\u3400-\u9fff]) +(?=[\u3400-\u9fff])", "", line.text) for line in result.lines
    ).strip()


class MediaReader:
    """Cache only local runtime objects and lookup metadata for this batch."""

    def __init__(self, lib: dict):
        self._source = MediaSource(lib)
        self._asr = self._ocr = None
        self._closed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        self._closed = True
        self._asr = self._ocr = None
        self._source.close()

    def _recognize(self, kind, data):
        if not data:
            raise MediaError("empty", "empty_file")
        if kind == "voice":
            pcm = _pcm(data)
            if not pcm or not any(pcm):
                return ""
            if self._asr is None:
                self._asr = _load_asr()
            return _transcribe(self._asr, pcm)
        if not (
            data.startswith(
                (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a", b"BM", b"II*\x00", b"MM\x00*")
            )
            or (data.startswith(b"RIFF") and data[8:12] == b"WEBP")
        ):
            raise MediaError("unsupported", "unsupported_image")
        if self._ocr is None:
            self._ocr = _load_ocr()
        return _ocr(self._ocr, data)

    def recognize(self, row: dict) -> dict:
        """Return fixed diagnostics. Never include exception text, paths or raw input."""
        engine = ""
        try:
            if self._closed:
                raise MediaError("unavailable", "reader_closed")
            data = self._source.read(row)
            kind = row["kind"]
            engine = _ENGINES[kind]
            text = self._recognize(kind, data)
            if text:
                return {"status": "ok", "text": text, "engine": engine, "reason": ""}
            status, reason = "empty", "no_text"
        except MediaError as exc:
            status, reason = exc.status, exc.reason
        except FileNotFoundError:
            status, reason = "missing", "media_not_found"
        except sqlite3.Error:
            status, reason = "failed", "voice_database_error"
        except ImportError:
            status, reason = "unavailable", "runtime_unavailable"
        except Exception:  # noqa: BLE001 - keep native exceptions and private data out of MCP.
            status, reason = "failed", "recognition_failed" if engine else "media_read_failed"
        return {"status": status, "text": "", "engine": engine, "reason": reason}
