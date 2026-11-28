"""E80B CPU/USB regressions; real J90S tests are opt-in via SN8_E80B_DUMP."""
from io import BytesIO
import os
from pathlib import Path
from struct import pack
import unittest

from boot_probe import load
from e80_bootloader import boot, enumerate_loader
from sn8.simsn8 import EndpointNAK, EndpointStall
from sn8.simsn8e80 import SN8F22E80B, BootloaderHost, UnsupportedHardware
from test_boot_probe import image


def cpu_for(flash=None):
    return SN8F22E80B(BytesIO(pack('<16384H', *(image() if flash is None else flash))))


class E80BTest(unittest.TestCase):
    def test_shared_engine_all_low_marker_bytes(self):
        for low in range(256):
            with self.subTest(low=low):
                target = 0x118 if low == 0xa4 else 0x1e
                cpu, steps = boot(image(0xa400 | low), target)
                self.assertEqual(steps, 394)
                self.assertEqual(cpu.ram[:0x80], [0] * 0x80)
                self.assertEqual(cpu.STKP, 7)
                self.assertEqual(cpu._stack_depth, 0)

    def test_shared_engine_marker_high_byte_ignored(self):
        for high in range(256):
            with self.subTest(high=high):
                cpu, steps = boot(image((high << 8) | 0xa4), 0x118)
                self.assertEqual(steps, 394)
                self.assertEqual(cpu.pc, 0x118)

    def test_image_length(self):
        with self.assertRaises(ValueError):
            SN8F22E80B(BytesIO(bytes(0x8100)))

    def test_memory_banking_and_hl_indirection(self):
        cpu = cpu_for()
        cpu.RBANK = 4
        cpu.H = 4
        cpu.L = 0x7f
        cpu.write(cpu.bankify(0x7f), 0xab)
        self.assertEqual(cpu.read(0x90), 0xab)
        cpu.write(0x90, 0xcd)
        self.assertEqual(cpu.read(0x47f), 0xcd)

    def test_yz_indirection(self):
        cpu = cpu_for()
        cpu.Y = 3
        cpu.Z = 0x40
        cpu.write(0x91, 0x9a)
        self.assertEqual(cpu.read(0x340), 0x9a)
        self.assertEqual(cpu.read(0x91), 0x9a)

    def test_unmapped_and_unmodeled_addresses_fail(self):
        cpu = cpu_for()
        for address in (0x480, 0x4ff, 0x600, 0x700, -1, 0xa5):
            with self.subTest(address=address):
                with self.assertRaises(UnsupportedHardware):
                    cpu.write(address, 1)
                with self.assertRaises(UnsupportedHardware):
                    cpu.read(address)

    def test_uninitialized_memory_fails(self):
        with self.assertRaises(ValueError):
            cpu_for().read(0x120)

    def test_recursive_indirect_access_fails(self):
        cpu = cpu_for()
        cpu.H = 0
        cpu.L = 0x91
        with self.assertRaises(UnsupportedHardware):
            cpu.read(0x90)

    def test_pll_readiness_and_readonly_bits(self):
        cpu = cpu_for()
        cpu.UPLL = 0x08  # Software cannot set ready.
        self.assertEqual(cpu.UPLL, 0)
        cpu.UPLL = 0x23
        self.assertEqual(cpu.UPLL & 0x08, 0x08)
        cpu.UPLL = 0x22
        self.assertFalse(cpu.UPLL & 0x08)

    def test_watchdog_clear_is_recorded(self):
        cpu = cpu_for()
        cpu.WDTR = 0x5a
        self.assertEqual(cpu.watchdog_clears, 1)

    def test_flash_commands_always_fail_without_modifying_flash(self):
        cpu = cpu_for()
        original = cpu.flash.copy()
        for command in (0, 0x5a, 0xc3, 0xa5, 0x3c):
            with self.subTest(command=command):
                with self.assertRaises(UnsupportedHardware):
                    cpu.PECMD = command
                self.assertEqual(cpu.flash, original)

    def test_extended_instruction_is_not_misdecoded_as_mov(self):
        flash = image()
        flash[0] = 0x3800  # MUL: not implemented, MUST NOT become B0MOV.
        with self.assertRaisesRegex(UnsupportedHardware, 'extended opcode'):
            cpu_for(flash).step()

    def test_com_is_not_old_cpu_push(self):
        flash = image()
        flash[0] = 0x0410
        cpu = cpu_for(flash)
        cpu.write(0x10, 0xff)
        cpu.step()
        self.assertEqual(cpu.A, 0)
        self.assertTrue(cpu.FZ)
        self.assertEqual(cpu._stack_depth, 0)

    def test_decm_does_not_skip_or_change_flags(self):
        flash = image()
        flash[0] = 0x3e11
        cpu = cpu_for(flash)
        cpu.write(0x11, 1)
        cpu.FZ = 0
        cpu.FC = 1
        cpu.step()
        self.assertEqual(cpu.read(0x11), 0)
        self.assertEqual(cpu.pc, 1)
        self.assertEqual(cpu.FZ, 0)
        self.assertEqual(cpu.FC, 1)

    def test_stack_underflow_and_overflow_fail(self):
        cpu = cpu_for()
        with self.assertRaises(UnsupportedHardware):
            cpu.ret()
        for _ in range(8):
            cpu.call(0)
        with self.assertRaises(UnsupportedHardware):
            cpu.call(0)

    def test_unimplemented_interrupts_fail(self):
        cpu = cpu_for()
        cpu.FGIE = 1
        cpu.INTEN0 = cpu.INTRQ0 = 0x10
        with self.assertRaises(UnsupportedHardware):
            cpu.tic()

    def test_out_of_range_movc_fails_instead_of_guessing_wrap(self):
        cpu = cpu_for()
        cpu.Y, cpu.Z = 0x40, 0
        with self.assertRaisesRegex(UnsupportedHardware, 'outside physical ROM'):
            cpu.movc()


class EP0Test(unittest.TestCase):
    def setUp(self):
        self.cpu = cpu_for()
        self.cpu.UCFG = 0x31
        self.cpu.UDA = 0x80
        self.cpu.UE0R = 0x80
        self.cpu.USB_INT_EN = 7

    def test_usb_ram_requires_enable(self):
        self.cpu.UCFG = 0
        with self.assertRaises(UnsupportedHardware):
            self.cpu.read(0x500)
        with self.assertRaises(UnsupportedHardware):
            self.cpu.write(0x500, 1)

    def test_setup_populates_mapped_fifo_and_status(self):
        cpu = self.cpu
        cpu.usb.sendSETUP(0x80, 6, 0x0100, 0x1234, 18)
        self.assertEqual(bytes(cpu.ram[0x500:0x508]),
                         bytes.fromhex('8006000134121200'))
        self.assertTrue(cpu.FEP0SETUP)
        self.assertTrue(cpu.FUSBIRQ)
        with self.assertRaises(EndpointNAK):
            cpu.usb.sendSETUP(0x80, 6, 0x0100, 0, 18)

    def test_ack_autoclears_and_records_in_completion(self):
        cpu = self.cpu
        cpu.ram[0x500:0x503] = b'abc'
        cpu.UE0R_C = 3
        cpu.UE0R = 0xa0
        self.assertEqual(cpu.usb.recv(0), b'abc')
        self.assertFalse(cpu.UE0R & 0x20)
        self.assertTrue(cpu.FEP0IN)
        self.assertTrue(cpu.FUSBIRQ)

    def test_out_packet(self):
        cpu = self.cpu
        cpu.UE0R = 0xa0
        cpu.usb.send(0, b'xyz')
        self.assertEqual(bytes(cpu.ram[0x500:0x503]), b'xyz')
        self.assertTrue(cpu.FEP0OUT)
        self.assertEqual(cpu.UE0R_C, 3)

    def test_stall_clears_on_next_setup(self):
        cpu = self.cpu
        cpu.UE0R = 0xd8
        with self.assertRaises(EndpointStall):
            cpu.usb.recv(0)
        cpu.usb.sendSETUP(0x80, 6, 0x0100, 0, 18)
        self.assertEqual(cpu.UE0R, 0x80)

    def test_bus_reset_does_not_require_ep0_already_enabled(self):
        cpu = self.cpu
        cpu.UE0R = 0
        cpu.usb.bus_reset()
        self.assertTrue(cpu.USTATUS1 & 2)
        self.assertTrue(cpu.FUSBIRQ)

    def test_usb_irq_enable_is_separate_from_cpu_irq_enable(self):
        cpu = self.cpu
        self.assertEqual(cpu.INTEN0, 0)
        cpu.USB_INT_EN = 0
        cpu.usb.sendSETUP(0x80, 6, 0x0100, 0, 18)
        self.assertTrue(cpu.FEP0SETUP)
        self.assertFalse(cpu.FUSBIRQ)

    def test_unmodeled_endpoint_fails(self):
        with self.assertRaises(UnsupportedHardware):
            self.cpu.usb.recv(1)

    def test_fifo_size_checks(self):
        cpu = self.cpu
        cpu.UE0R = 0xa0
        with self.assertRaises(ValueError):
            cpu.usb.send(0, bytes(65))
        cpu.UE0R_C = 65
        with self.assertRaises(ValueError):
            cpu.usb.recv(0)

    def test_host_timeout_is_instruction_bounded(self):
        self.cpu.flash[0] = 0x8000  # CPU never services setup.
        host = BootloaderHost(self.cpu, max_steps=12)
        with self.assertRaises(TimeoutError):
            host.controlRead(0x80, 6, 0x0100, 0, 18)


DUMP = os.environ.get('SN8_E80B_DUMP')


@unittest.skipUnless(DUMP, 'Set SN8_E80B_DUMP to opt into real firmware tests')
class J90SIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.flash = load(Path(DUMP))

    def loader(self):
        flash = self.flash.copy()
        flash[0x100] &= 0xff00
        cpu, _ = boot(flash, 0x26)
        host = BootloaderHost(cpu)
        host.reset()
        return cpu, host

    def test_real_boot_and_enumeration(self):
        _, steps = boot(self.flash, 0x118)
        self.assertEqual(steps, 394)
        cpu, device, config, report = enumerate_loader(self.flash)
        self.assertEqual(device[8:12], bytes.fromhex('da0922d0'))
        self.assertEqual(len(config), 34)
        self.assertEqual(len(report), 24)
        self.assertEqual(cpu.UDA & 0x7f, 1)

    def test_fresh_loader_harmless_feature_roundtrip(self):
        cpu, host = self.loader()
        original = cpu.flash.copy()
        packet = bytes([7, 2]) + bytes(62)
        host.controlWrite(0x21, 9, 0x0307, 0, packet)
        self.assertEqual(host.controlRead(0xa1, 1, 0x0307, 0, 64), packet)
        self.assertEqual(cpu.flash, original)

    def test_stall_then_successful_new_setup(self):
        _, host = self.loader()
        with self.assertRaises(EndpointStall):
            host.controlRead(0x80, 6, 0x0300, 0, 16)
        self.assertEqual(len(host.controlRead(0x80, 6, 0x0100, 0, 18)), 18)

    def test_flash_command_stops_in_real_firmware_before_mutation(self):
        cpu, host = self.loader()
        original = cpu.flash.copy()
        # One-word program at ROM 0x0100, NO erase bit; simulated only.
        packet = bytes([7, 1, 0, 1, 0, 0, 0, 0]) + bytes(56)
        with self.assertRaisesRegex(UnsupportedHardware, 'Flash command'):
            host.controlWrite(0x21, 9, 0x0307, 0, packet)
        self.assertEqual(cpu.flash, original)

    def test_post_descriptor_get_report_stops_on_undocumented_lookup(self):
        cpu, _, _, _ = enumerate_loader(self.flash)
        host = BootloaderHost(cpu)
        packet = bytes([7, 2]) + bytes(62)
        host.controlWrite(0x21, 9, 0x0307, 0, packet)
        # Known limitation: completion processing attempts MOVC above 0x3fff.
        # Do not make this pass by inventing ROM mirroring or zero-filled ROM.
        with self.assertRaisesRegex(UnsupportedHardware, 'outside physical ROM'):
            host.controlRead(0xa1, 1, 0x0307, 0, 64)


if __name__ == '__main__':
    unittest.main()
