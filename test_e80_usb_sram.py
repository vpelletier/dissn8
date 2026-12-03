"""Power-on USB SRAM is an explicit lab precondition, never an on-read fixup."""
import unittest

from e80_bootloader import boot
from sn8.simsn8e80 import UnsupportedHardware
from test_boot_probe import image
from test_e80 import cpu_for


class USBSRAMTest(unittest.TestCase):
    def prepare_packet(self, initial_byte=None):
        cpu = cpu_for(usb_ram_initial_byte=initial_byte)
        cpu.UCFG, cpu.UDA = 0x31, 0x80
        cpu.EP3FIFO_ADDR, cpu.EP4FIFO_ADDR = 0x50, 0x90
        # Captured updated application writes sixteen bytes, then arms 64.
        cpu.ram[0x550:0x560] = list(range(16))
        cpu.UE3R_C, cpu.UE3R = 64, 0xa0
        return cpu

    def test_unknown_tail_stays_unknown_without_transferring_or_acking(self):
        cpu = self.prepare_packet()
        before = cpu.ram.copy()
        with self.assertRaisesRegex(
                UnsupportedHardware, r'EP3 IN FIFO 0x550..0x58f.*48.*0x560.*--usb-ram-initial-byte'):
            cpu.usb.peek_in(3)
        self.assertEqual(cpu.ram, before)
        self.assertEqual(cpu.UE3R_C, 64)
        self.assertEqual(cpu.UE3R, 0xa0)
        self.assertEqual(cpu.EP_ACK, 0)
        self.assertEqual(cpu.ram[0x560:0x590], [None] * 48)

    def test_power_on_pattern_not_response_padding_or_truncation(self):
        for pattern in (0, 0xa5, 0xff):
            with self.subTest(pattern=pattern):
                cpu = self.prepare_packet(pattern)
                packet = bytes(range(16)) + bytes([pattern]) * 48
                self.assertEqual(cpu.usb.peek_in(3), packet)
                self.assertEqual(len(packet), cpu.UE3R_C)
                self.assertEqual(cpu.EP_ACK, 0)
                cpu.usb.complete_in(3, packet)
                self.assertEqual(cpu.EP_ACK, 4)
                self.assertEqual(cpu.UE3R, 0x80)

    def test_firmware_writes_override_the_initial_pattern(self):
        cpu = self.prepare_packet(0xa5)
        cpu.write(0x560, 0x42)
        self.assertEqual(cpu.usb.peek_in(3)[16:], b'\x42' + bytes([0xa5]) * 47)

    def test_general_ram_is_not_initialized_by_the_option(self):
        cpu = cpu_for(usb_ram_initial_byte=0)
        self.assertEqual(cpu.ram[0x500:0x600], [0] * 256)
        for address in (0, 0x80, 0x88, 0x100, 0x47f):
            with self.assertRaisesRegex(ValueError, 'Uninitialized'):
                cpu.read(address)
        with self.assertRaisesRegex(UnsupportedHardware, 'USB RAM accessed while disabled'):
            cpu.read(0x500)

    def test_bus_reset_and_usbram_enable_do_not_reapply_the_pattern(self):
        cpu = self.prepare_packet(0xa5)
        cpu.write(0x560, 0x42)
        cpu.usb.bus_reset()
        cpu.UCFG = 0
        cpu.UCFG = 0x31
        self.assertEqual(cpu.read(0x560), 0x42)
        self.assertEqual(cpu.read(0x561), 0xa5)

    def test_cpu_cold_reset_reapplies_declared_power_on_state(self):
        cpu = self.prepare_packet(0xa5)
        cpu.write(0x560, 0x42)
        cpu.reset()
        self.assertEqual(cpu.usb_ram_initial_byte, 0xa5)
        self.assertEqual(cpu.ram[0x500:0x600], [0xa5] * 256)
        self.assertIsNone(cpu.ram[0x100])
        self.assertEqual(cpu.UE3R, 0)

    def test_shared_loader_boot_accepts_initial_state_without_modifying_flash(self):
        flash = image(0)
        cpu, _ = boot(flash, 0x1e, usb_ram_initial_byte=0xa5)
        self.assertEqual(cpu.flash, flash)
        self.assertEqual(cpu.ram[0x500:0x600], [0xa5] * 256)

    def test_invalid_pattern_rejected(self):
        for value in (-1, 256, '0', 1.5):
            with self.assertRaisesRegex(ValueError, 'usb_ram_initial_byte'):
                cpu_for(usb_ram_initial_byte=value)


if __name__ == '__main__':
    unittest.main()
