"""Offline tests: python -B -m unittest -v test_media

The two end-to-end tests use only a locally drawn image and Windows speech
synthesis. They skip unavailable Windows capabilities and never install models.
"""

import io
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import wave
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import media
from media_sources import MediaSource


def message(kind="voice", **changes):
    return {
        "session_id": "test-room",
        "message_id": "18446744073709551613",
        "kind": kind,
        "local_id": 7,
        "ts": 123,
        "shard": "message/message_2.db",
        "body": "not a file name",
    } | changes


def opus_voice(pcm):
    """Wrap synthetic 16 kHz mono samples into WeChat's 20 ms Opus packets."""
    import opuslib_next as opus

    encoder = opus.Encoder(16000, 1, opus.APPLICATION_VOIP)
    encoder.bitrate = 64000
    data = bytearray(b"#!OPUS_RAW_V1\x02\x01\x00")
    for offset in range(0, len(pcm), 640):
        packet = encoder.encode(pcm[offset : offset + 640].ljust(640, b"\0"), 320)
        data.extend(len(packet).to_bytes(2, "little"))
        data.extend(packet)
    return bytes(data)


class MediaTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.base = Path(work.name)
        self.root = self.base / "快照"
        self.db_dir = self.root / "message"
        self.db_dir.mkdir(parents=True)
        for name in ("message_2.db", "message_10.db", "biz_message_0 (2).db"):
            (self.db_dir / name).touch()
        self.lib = {"root": str(self.root), "storage_root": str(self.base), "wxid": "test-owner"}
        offline = patch("urllib.request.urlopen", side_effect=AssertionError("network access"))
        self.offline = offline.start()
        self.addCleanup(offline.stop)

    def voices(self, n, entries):
        path = self.db_dir / f"media_{n}.db"
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript("""
                CREATE TABLE Name2Id(user_name TEXT);
                CREATE TABLE VoiceInfo(chat_name_id INTEGER, svr_id INTEGER,
                                       voice_data BLOB, create_time INTEGER DEFAULT 123);
            """)
            for i, (sid, server, blob) in enumerate(entries, 1):
                db.execute("INSERT INTO Name2Id(rowid,user_name) VALUES(?,?)", (i, sid))
                db.execute("INSERT INTO VoiceInfo VALUES(?,?,?,123)", (i, server, blob))
        return path

    def preview(self, row, kind, name, data):
        identity = [str(self.root), row["session_id"], 2, 7, row["message_id"]]
        folder = self.base / "previews" / sha256(json.dumps(identity).encode()).hexdigest()
        folder.mkdir(parents=True)
        (folder / "preview.json").write_text(
            json.dumps({"kind": kind, "status": "available", "path": name})
        )
        if data is not None:
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / name).write_bytes(data)
        return folder

    def test_session_binding_and_uint64(self):
        self.voices(0, [("other", -3, b"wrong"), ("test-room", -5, b"wrong")])
        self.voices(1, [("test-room", -3, b"correct")])
        before = {p.name: p.stat().st_mtime_ns for p in self.db_dir.iterdir()}
        with closing(MediaSource(self.lib)) as source:
            self.assertEqual(source.read(message()), b"correct")
            self.assertEqual(source.read(message(message_id="-3")), b"correct")
        with media.MediaReader(self.lib) as reader:
            for changes in (
                {"session_id": "unknown"},
                {"message_id": "0"},
                {"message_id": "18446744073709551616"},
                {"message_id": ""},
            ):
                self.assertEqual(reader.recognize(message(**changes))["status"], "missing")
        self.assertEqual(before, {p.name: p.stat().st_mtime_ns for p in self.db_dir.iterdir()})

    def test_conflicting_shards_and_uncheckpointed_db(self):
        self.voices(0, [("test-room", -3, b"first")])
        path = self.voices(1, [("test-room", -3, b"second")])
        with media.MediaReader(self.lib) as reader:
            self.assertEqual(reader.recognize(message())["reason"], "ambiguous_voice")
        Path(str(path) + "-wal").write_bytes(b"pending")
        with media.MediaReader(self.lib) as reader:
            self.assertEqual(reader.recognize(message())["status"], "unavailable")

    def test_preview_exact_identity(self):
        self.preview(message(), "audio", "resources/audio/a.wav", b"synthetic")
        with closing(MediaSource(self.lib)) as source:
            self.assertEqual(source.read(message(shard=r"message\message_2.db")), b"synthetic")
        with media.MediaReader(self.lib) as reader:
            for row in (
                message("image"),
                message(shard="message/message_10.db"),
                message(local_id=8),
                message(session_id="other"),
                message(message_id="1"),
            ):
                self.assertEqual(reader.recognize(row)["status"], "missing")

    def test_preview_misses_do_not_touch_disk_or_hide_voice(self):
        self.preview(message("image", message_id="1"), "image", "one.jpg", b"cached")
        self.voices(0, [("test-room", -3, b"voice in snapshot")])
        row = message("image")
        with media.MediaReader(self.lib) as reader:
            self.assertEqual(reader.recognize(row)["status"], "missing")
            with patch.object(Path, "lstat", side_effect=AssertionError("unexpected lookup")) as lookup:
                for i in range(2, 50):
                    self.assertEqual(reader.recognize(dict(row, message_id=str(i)))["status"], "missing")
                lookup.assert_not_called()
            self.assertEqual(reader._source.read(message()), b"voice in snapshot")
            self.preview(row, "image", "two.jpg", b"added later")
            self.assertEqual(reader.recognize(row)["status"], "missing")
        with closing(MediaSource(self.lib)) as source:
            self.assertEqual(source.read(row), b"added later")

    def test_untrusted_path_and_redaction(self):
        row = message("image", session_id="private-test-id", body="private-test-body")
        folder = self.preview(row, "image", "../private-test.png", None)
        (folder.parent / "private-test.png").write_bytes(b"not an image")
        with media.MediaReader(self.lib) as reader:
            result = reader.recognize(row)
            self.assertEqual(
                result, {"status": "failed", "text": "", "engine": "", "reason": "invalid_resource_path"}
            )
        self.assertEqual(reader.recognize(row)["reason"], "reader_closed")
        for name in (
            r"\\host\share\private-test.png",
            "C:/private-test.png",
            "a.png:alternate.png",
            "../a.png",
            r"dir\..\a.png",
        ):
            lib = {"media_export_dir": str(self.base), "media_map": [dict(row, path=name)]}
            with media.MediaReader(lib) as reader:
                self.assertEqual(reader.recognize(row)["reason"], "invalid_resource_path")

    def test_explicit_and_moect_exports(self):
        row = message("image")
        (self.base / "ok.jpg").write_bytes(b"verified")
        export = self.base / "demo.jsonl"
        meta = {"metadata": {"session": "test-room"}}
        entry = {
            "kind": "image",
            "server_id": row["message_id"],
            "create_time": row["ts"],
            "resources": [
                {"kind": "image", "status": "available", "role": "thumbnail", "path": "small.jpg"},
                {"kind": "image", "status": "available", "role": "main", "path": "ok.jpg"},
            ],
        }
        export.write_text(json.dumps(meta) + "\n" + json.dumps(entry), encoding="utf-8")
        with closing(MediaSource({"media_map": export})) as source:
            self.assertEqual(source.read(row), b"verified")
        with media.MediaReader({"media_map": export}) as reader:
            self.assertEqual(reader.recognize(dict(row, ts=222))["reason"], "export_timestamp_mismatch")
            self.assertEqual(reader.recognize(dict(row, session_id="other"))["status"], "missing")
        export.write_text(json.dumps(entry), encoding="utf-8")
        with media.MediaReader({"media_map": export}) as reader:
            self.assertEqual(reader.recognize(row)["reason"], "unbound_export")
        manifest = self.base / "media-map.json"
        lib = {"media_export_dir": str(self.base)}
        manifest.write_text(json.dumps([dict(row, path="ok.jpg"), dict(row, path="other.jpg")]))
        with media.MediaReader(lib) as reader:
            self.assertEqual(reader.recognize(row)["reason"], "ambiguous_export")

    def test_directory_layout_and_silence(self):
        row = message()
        folder = self.base / sha256(row["session_id"].encode()).hexdigest() / "voice"
        folder.mkdir(parents=True)
        with wave.open(str(folder / (row["message_id"] + ".wav")), "wb") as wav:
            wav.setparams((2, 2, 24000, 0, "NONE", ""))
            wav.writeframes(bytes(24000 * 4))
        with media.MediaReader({"media_export_dir": self.base}) as reader:
            self.assertEqual(reader.recognize(row)["status"], "empty")
            self.assertEqual(reader.recognize(message(session_id="another"))["status"], "missing")
            self.assertEqual(reader.recognize(message("text"))["status"], "unsupported")
        # A present but foreign-account map must not enable filename lookup.
        manifest = self.base / "media-map.json"
        manifest.write_text(json.dumps([dict(row, path="other.wav", wxid="another-owner")]))
        with media.MediaReader(dict(self.lib, media_export_dir=self.base)) as reader:
            self.assertEqual(reader.recognize(row)["status"], "missing")

    def test_truncated_silk_and_unknown_format(self):
        self.voices(
            0, [("test-room", -3, b"\x02#!SILK_V3\x1b\x00abc"), ("test-room", 2, b"not a supported stream")]
        )
        with media.MediaReader(self.lib) as reader:
            self.assertEqual(reader.recognize(message())["reason"], "invalid_silk_packets")
            self.assertEqual(reader.recognize(message(message_id="2"))["status"], "unsupported")

    def test_opus_packet_loss_and_truncation(self):
        if not media.readiness()["voice"]["opus"]:
            self.skipTest("No local Opus decoder")
        clip = opus_voice(b"\x32\x00" * 640)
        header = clip[:16]
        self.assertEqual(len(media._pcm(clip + b"\x00\x00")), 3 * 640)
        self.assertEqual(media._pcm(header + b"\x00\x00"), b"")
        self.voices(
            0,
            [
                ("test-room", 1, clip[:-1]),
                ("test-room", 2, header + b"\x02"),
                ("test-room", 3, header[:13] + b"\x09\x01\x00"),
            ],
        )
        with media.MediaReader(self.lib) as reader:
            for i in ("1", "2", "3"):
                self.assertEqual(reader.recognize(message(message_id=i))["status"], "unsupported")

    def test_model_integrity_and_no_implicit_network(self):
        path = self.base / "fake.wav"
        with wave.open(str(path), "wb") as wav:
            wav.setparams((1, 2, 16000, 0, "NONE", ""))
            wav.writeframes(b"\x10\x00" * 16000)
        lib = {"media_map": [dict(message(), path=str(path))]}
        with patch.object(media, "_model_dir", return_value=self.base):
            self.assertFalse(media.readiness()["voice"]["ready"])
            with media.MediaReader(lib) as reader:
                self.assertEqual(reader.recognize(message())["status"], "unavailable")
            self.offline.assert_not_called()
            with (
                patch("urllib.request.urlopen", return_value=io.BytesIO(b"corrupt")),
                self.assertRaises(RuntimeError),
            ):
                media.prepare_models()
            self.assertEqual(list(self.base.glob("*.part")), [])
            self.assertFalse((self.base / "model.int8.onnx").exists())

    def generate(self, script):
        if sys.platform != "win32":
            self.skipTest("Windows synthetic fixture")
        result = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "$ErrorActionPreference='Stop'\n" + script,
            ],
            cwd=self.base,
            capture_output=True,
            timeout=45,
            check=False,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if result.returncode == 77:
            self.skipTest("No local Mandarin voice")
        self.assertEqual(result.returncode, 0, "Failed to create local synthetic fixture")

    def test_real_chinese_ocr_on_synthetic_preview(self):
        if not media.readiness()["image"]["chinese"]:
            self.skipTest("No Windows Chinese OCR")
        self.generate("""
            Add-Type -AssemblyName System.Drawing
            $bitmap = [Drawing.Bitmap]::new(760,140)
            $g = [Drawing.Graphics]::FromImage($bitmap)
            $g.Clear([Drawing.Color]::White)
            $font = [Drawing.Font]::new('Microsoft YaHei',40)
            $g.DrawString('今天下午三点开会',$font,[Drawing.Brushes]::Black,24,24)
            $bitmap.Save([IO.Path]::GetFullPath('synthetic.png'),[Drawing.Imaging.ImageFormat]::Png)
            $g.Dispose()
            $font.Dispose()
            $bitmap.Dispose()
        """)
        row = message("image")
        self.preview(
            row, "image", "resources/image/fixture.png", (self.base / "synthetic.png").read_bytes()
        )
        with media.MediaReader(self.lib) as reader:
            result = reader.recognize(row)
            self.assertEqual(result["status"], "ok", result["reason"])
            self.assertIn("下午三点", result["text"])
        self.offline.assert_not_called()

    def test_real_chinese_asr_on_synthetic_silk_opus_wav(self):
        if not media.readiness()["voice"]["ready"]:
            self.skipTest("Install the ASR runtime and run media.prepare_models() first")
        import pysilk

        self.generate("""
            Add-Type -AssemblyName System.Speech
            $voice = [System.Speech.Synthesis.SpeechSynthesizer]::new()
            $cn = $voice.GetInstalledVoices() | Where-Object { $_.VoiceInfo.Culture.Name -eq 'zh-CN' } |
                Select-Object -First 1
            if (-not $cn) {exit 77}
            $voice.SelectVoice($cn.VoiceInfo.Name)
            $format = [System.Speech.AudioFormat.SpeechAudioFormatInfo]::new(16000,16,1)
            $voice.SetOutputToWaveFile([IO.Path]::GetFullPath('synthetic.wav'),$format)
            $voice.Speak('今天下午三点开会，请大家准时参加。')
            $voice.Dispose()
        """)
        path = self.base / "synthetic.wav"
        with wave.open(str(path), "rb") as wav:
            pcm = wav.readframes(wav.getnframes())
        silk = pysilk.encode(pcm, sample_rate=16000)
        self.voices(
            0,
            [
                ("test-room", -3, silk),
                ("test-room", 2, silk[1:] + b"\xff\xff"),
                ("test-room", 4, opus_voice(pcm)),
            ],
        )
        self.preview(message(message_id="3"), "audio", "resources/audio/fixture.wav", path.read_bytes())
        with media.MediaReader(self.lib) as reader:
            for row in (
                message(),
                message(message_id="2"),
                message(message_id="3"),
                message(message_id="4"),
            ):
                result = reader.recognize(row)
                self.assertEqual(result["status"], "ok", result["reason"])
                self.assertIn("下午三点", result["text"])
        self.offline.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
