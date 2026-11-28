"""Dependency-free tests for the deliberately limited E80B reset-path probe."""
from pathlib import Path
import struct
import tempfile
import unittest

from boot_probe import load, run


def image(marker=0xa4a4):
    """Synthetic reset path using the audited J90S instruction encodings."""
    flash = [0] * 0x4000
    flash[:4] = [0x2d00, 0x2fd2, 0x3700, 0x8017]
    flash[0x17:0x1e] = [
        0xff17, 0x3401, 0x3300, 0x0d00, 0x06a4, 0x801e, 0x8118,
    ]
    flash[0x100] = marker
    flash[0x3f17:0x3f1e] = [
        0x3100, 0x307f, 0x2b90, 0x2680, 0xbf19, 0x2b90, 0x0e00,
    ]
    return flash


class BootProbeTest(unittest.TestCase):
    def test_every_low_marker_byte(self):
        for low in range(256):
            with self.subTest(low=low):
                target, steps = run(image(0xa400 | low))
                self.assertEqual(target, 0x118 if low == 0xa4 else 0x1e)
                self.assertEqual(steps, 394)

    def test_marker_high_byte_is_ignored(self):
        for high in range(256):
            with self.subTest(high=high):
                self.assertEqual(run(image((high << 8) | 0xa4))[0], 0x118)

    def test_ram_clear_runs_with_nonzero_initial_ram(self):
        ram = [0xa5] * 0x800
        self.assertEqual(run(image(), initial_ram=ram), (0x118, 394))
        self.assertEqual(ram, [0xa5] * 0x800)

    def test_flash_is_not_modified(self):
        flash = image()
        original = flash.copy()
        run(flash)
        self.assertEqual(flash, original)

    def test_unknown_instruction_stops(self):
        flash = image()
        flash[0] = 0x1234
        with self.assertRaisesRegex(NotImplementedError, "ROM 0000"):
            run(flash)

    def test_flash_command_write_is_not_emulated(self):
        flash = image()
        flash[0] = 0x2faf  # B0MOV PECMD,A must never be silently accepted.
        with self.assertRaises(NotImplementedError):
            run(flash)

    def test_instruction_limit(self):
        flash = image()
        flash[0] = 0x8000
        with self.assertRaisesRegex(RuntimeError, "limit"):
            run(flash, max_steps=10)

    def test_return_underflow(self):
        flash = image()
        flash[0] = 0x0e00
        with self.assertRaisesRegex(RuntimeError, "underflow"):
            run(flash)

    def test_image_size(self):
        with self.assertRaises(ValueError):
            run([0])
        with self.assertRaises(ValueError):
            run(image(), initial_ram=[0])


class DumpLoaderTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name)
        self.flash = image()
        self.raw = struct.pack("<16384H", *self.flash)

    def text(self):
        return "Memory dump:\n" + "\n".join(
            f"{offset // 2:04x}: {self.raw[offset:offset + 56].hex()}"
            for offset in range(0, len(self.raw), 56)
        )

    def test_raw(self):
        path = self.path / "flash.bin"
        path.write_bytes(self.raw)
        self.assertEqual(load(path), self.flash)

    def test_word_addressed_text(self):
        path = self.path / "dump.txt"
        path.write_text(self.text())
        self.assertEqual(load(path), self.flash)

    def test_container_header_rejected(self):
        path = self.path / "container.bin"
        path.write_bytes(bytes(256) + self.raw)
        with self.assertRaises(ValueError):
            load(path)

    def test_missing_record_rejected(self):
        path = self.path / "dump.txt"
        path.write_text("\n".join(self.text().splitlines()[:-1]))
        with self.assertRaisesRegex(ValueError, "complete"):
            load(path)

    def test_duplicate_record_rejected(self):
        path = self.path / "dump.txt"
        path.write_text(self.text() + "\n0000: 002d")
        with self.assertRaisesRegex(ValueError, "Overlapping"):
            load(path)

    def test_out_of_range_record_rejected(self):
        path = self.path / "dump.txt"
        path.write_text(self.text() + "\n4000: 0000")
        with self.assertRaisesRegex(ValueError, "exceeds"):
            load(path)


if __name__ == "__main__":
    unittest.main()
