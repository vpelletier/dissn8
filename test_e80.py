"""E80B CPU/USB regressions; real J90S tests are opt-in via SN8_E80B_DUMP."""
from io import BytesIO
import os
from pathlib import Path
from struct import pack
import unittest

from boot_probe import load
from e80_bootloader import boot, enumerate_loader, flash_probe, program_packet
from sn8.simsn8 import EndpointNAK, EndpointStall
from sn8.simsn8e80 import (
    SN8F22E80B, BootloaderHost, UnsupportedHardware, FlashPolicyError,
)
from test_boot_probe import image


def cpu_for(flash=None, *, emulate_flash=False, high_clock_divider=None,
            usb_ram_initial_byte=None):
    return SN8F22E80B(
        BytesIO(pack('<16384H', *(image() if flash is None else flash))),
        emulate_flash=emulate_flash,
        high_clock_divider=high_clock_divider,
        usb_ram_initial_byte=usb_ram_initial_byte,
    )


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
        for address in (0x480, 0x4ff, 0x600, 0x700, -1, 0xb0):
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

    def test_gpio_wakeup_configuration_reset_and_readback(self):
        cpu = cpu_for()
        self.assertEqual(cpu.P0W, 0)
        self.assertEqual(cpu.P1W, 0)
        for value in range(256):
            cpu.P0W = value
            cpu.P1W = value
            self.assertEqual(cpu.read(0x9b), value)
            self.assertEqual(cpu.read(0x9c), value & 0xbf)
        cpu.reset()
        self.assertEqual(cpu.P0W, 0)
        self.assertEqual(cpu.P1W, 0)

    def test_gpio_wakeup_configuration_does_not_invent_pin_events(self):
        cpu = cpu_for()
        cpu.P0W = 0xff
        cpu.P1W = 0xff
        self.assertEqual(cpu.INTRQ0, 0)
        self.assertEqual(cpu.INTRQ1, 0)
        with self.assertRaises(UnsupportedHardware):
            cpu.wake()

    def test_gpio_wakeup_bit_instructions(self):
        flash = image()
        flash[:4] = [0x6a9b, 0x629b, 0x6e9c, 0x6f9c]
        cpu = cpu_for(flash)
        cpu.step()  # B0BSET P0W.2
        self.assertEqual(cpu.P0W, 4)
        cpu.step()  # B0BCLR P0W.2
        self.assertEqual(cpu.P0W, 0)
        cpu.step()  # B0BSET P1W.6 (reserved)
        self.assertEqual(cpu.P1W, 0)
        cpu.step()  # B0BSET P1W.7
        self.assertEqual(cpu.P1W, 0x80)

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
        flash[0] = 0x3c00  # CALLHL: not implemented, MUST NOT become B0MOV.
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

    def test_usb_interrupt_dispatches_between_instructions(self):
        cpu = cpu_for()
        cpu.FGIE = 1
        cpu.INTEN0 = cpu.INTRQ0 = 0x10
        cpu.tic()
        self.assertEqual(cpu.pc, 0)
        cpu.step()
        self.assertEqual(cpu.pc, 0x0c)
        self.assertEqual(cpu.INTRQ0, 0x10)
        self.assertFalse(cpu.FGIE)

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

    def test_disabled_endpoint_naks(self):
        with self.assertRaises(EndpointNAK):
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


class FlashModelTest(unittest.TestCase):
    def setUp(self):
        self.cpu = cpu_for([0xffff] * 0x4000, emulate_flash=True)
        self.cpu.Y, self.cpu.Z = 2, 0

    def source(self, words, address=0x120, requested=None):
        cpu = self.cpu
        cpu.H = (((len(words) if requested is None else requested) - 1) << 3) | (address >> 8)
        cpu.L = address & 0xff
        for index, word in enumerate(words):
            cpu.write(address + index * 2, word & 0xff)
            cpu.write(address + index * 2 + 1, word >> 8)

    def test_clear_is_no_operation(self):
        original = self.cpu.flash.copy()
        self.cpu.PECMD = 0
        self.assertEqual(self.cpu.flash, original)
        self.assertEqual(self.cpu.flash_operations, [])

    def test_erase_exactly_one_256_word_page(self):
        cpu = self.cpu
        cpu.flash[:] = [0] * 0x4000
        cpu.PECMD = 0xc3
        self.assertEqual(cpu.flash[:0x200], [0] * 0x200)
        self.assertEqual(cpu.flash[0x200:0x300], [0xffff] * 256)
        self.assertEqual(cpu.flash[0x300:], [0] * 0x3d00)
        operation, = cpu.flash_operations
        self.assertEqual((operation.address, operation.word_count), (0x200, 256))

    def test_erase_alignment_is_explicitly_required(self):
        cpu = self.cpu
        original = cpu.flash.copy()
        cpu.Z = 1
        with self.assertRaisesRegex(UnsupportedHardware, 'aligned'):
            cpu.PECMD = 0xc3
        self.assertEqual(cpu.flash, original)
        self.assertEqual(cpu.flash_operations, [])

    def test_little_endian_program_and_high_ram_bank(self):
        words = [0x1234, 0xabcd, 0x0000, 0xff00]
        self.source(words, address=0x320)
        self.cpu.PECMD = 0x5a
        self.assertEqual(self.cpu.flash[0x200:0x204], words)
        self.assertEqual(self.cpu.flash[0x204], 0xffff)
        operation, = self.cpu.flash_operations
        self.assertEqual(operation.source, 0x320)
        self.assertEqual(operation.word_count, 4)

    def test_maximum_32_word_program(self):
        words = list(range(32))
        self.source(words)
        self.cpu.PECMD = 0x5a
        self.assertEqual(self.cpu.flash[0x200:0x220], words)
        self.assertEqual(self.cpu.flash[0x220], 0xffff)

    def test_program_stops_at_page_boundary_without_reading_extra_source(self):
        self.cpu.Z = 0x1e
        # Only two words are initialized: the rest MUST NOT be read.
        self.source([0x1122, 0x3344], requested=32)
        self.cpu.PECMD = 0x5a
        self.assertEqual(self.cpu.flash[0x21d:0x221], [0xffff, 0x1122, 0x3344, 0xffff])
        operation, = self.cpu.flash_operations
        self.assertEqual(operation.word_count, 2)
        self.assertEqual(operation.requested_word_count, 32)

    def test_program_can_clear_additional_bits(self):
        self.cpu.flash[0x200] = 0xf0ff
        self.source([0x00f0])
        self.cpu.PECMD = 0x5a
        self.assertEqual(self.cpu.flash[0x200], 0x00f0)

    def test_zero_to_one_guard_validates_whole_payload_before_mutation(self):
        self.cpu.flash[0x200:0x202] = [0xffff, 0]
        original = self.cpu.flash.copy()
        self.source([0x1234, 0xffff])
        with self.assertRaisesRegex(FlashPolicyError, 'erase first'):
            self.cpu.PECMD = 0x5a
        self.assertEqual(self.cpu.flash, original)
        self.assertEqual(self.cpu.flash_operations, [])

    def test_policy_blocks_both_bootloader_pages(self):
        cpu = self.cpu
        self.source([0])
        for address in (0, 0x80, 0xff, 0x3f00, 0x3fff):
            for command in (0x5a, 0xc3):
                with self.subTest(address=address, command=command):
                    cpu.Y, cpu.Z = address >> 8, address & 0xff
                    with self.assertRaises(FlashPolicyError):
                        cpu.PECMD = command
        self.assertEqual(cpu.flash, [0xffff] * 0x4000)
        self.assertEqual(cpu.flash_operations, [])

    def test_unmapped_flash_address_never_aliases_bottom_page(self):
        cpu = self.cpu
        self.source([0])
        cpu.Y = 0x40
        with self.assertRaisesRegex(UnsupportedHardware, 'outside physical ROM'):
            cpu.PECMD = 0x5a
        self.assertEqual(cpu.flash[0], 0xffff)

    def test_unknown_commands_still_fail_with_flash_enabled(self):
        cpu = self.cpu
        for command in (0xa5, 0x3c, 0xff):
            with self.subTest(command=command):
                with self.assertRaisesRegex(UnsupportedHardware, 'Undocumented'):
                    cpu.PECMD = command
        self.assertEqual(cpu.flash, [0xffff] * 0x4000)

    def test_uninitialized_source_does_not_partially_program(self):
        cpu = self.cpu
        self.source([0x1234], requested=2)
        with self.assertRaisesRegex(ValueError, 'Uninitialized'):
            cpu.PECMD = 0x5a
        self.assertEqual(cpu.flash, [0xffff] * 0x4000)
        self.assertEqual(cpu.flash_operations, [])

    def test_non_general_ram_source_is_rejected_atomically(self):
        cpu = self.cpu
        for source in (0x7f, 0x80, 0x47f, 0x480, 0x500):
            with self.subTest(source=source):
                cpu.H, cpu.L = source >> 8, source & 0xff
                # Initialize the valid leading byte to get to the boundary.
                if source in (0x7f, 0x47f):
                    cpu.write(source, 0)
                with self.assertRaises(UnsupportedHardware):
                    cpu.PECMD = 0x5a
        self.assertEqual(cpu.flash, [0xffff] * 0x4000)

    def test_last_application_word_truncates_before_bootloader(self):
        cpu = self.cpu
        cpu.Y, cpu.Z = 0x3e, 0xff
        self.source([0x1357], requested=32)
        cpu.PECMD = 0x5a
        self.assertEqual(cpu.flash[0x3eff], 0x1357)
        self.assertEqual(cpu.flash[0x3f00:], [0xffff] * 256)

    def test_report_builder_validates_payload(self):
        for words in ([], [0] * 29, [-1], [0x10000]):
            with self.subTest(words=words):
                with self.assertRaises(ValueError):
                    program_packet(0x200, words)
        packet = program_packet(0x234, [0x1234, 0xabcd])
        self.assertEqual(len(packet), 64)
        self.assertEqual(packet[:12], bytes.fromhex('07010802340000003412cdab'))


DUMP = os.environ.get('SN8_E80B_DUMP')


@unittest.skipUnless(DUMP, 'Set SN8_E80B_DUMP to opt into real firmware tests')
class J90SIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.flash = load(Path(DUMP))

    def loader(self, *, emulate_flash=False):
        flash = self.flash.copy()
        flash[0x100] &= 0xff00
        cpu, _ = boot(flash, 0x26, emulate_flash=emulate_flash)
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
        self.assertEqual(cpu.pc, 0x3f7b)
        self.assertEqual((cpu.Y << 8) | cpu.Z, 0x4023)
        self.assertEqual(cpu.ram[0x11:0x13], [0, 0])

    def test_real_loader_full_page_erase_program_after_enumeration(self):
        cpu, _, _, _ = enumerate_loader(self.flash, emulate_flash=True)
        original = cpu.flash.copy()
        operations = flash_probe(cpu)
        self.assertEqual(len(operations), 17)
        self.assertEqual(operations[0].command, 0xc3)
        programs = operations[1:]
        self.assertTrue(all(op.command == 0x5a for op in programs))
        self.assertEqual(sum(op.word_count for op in programs), 256)
        self.assertTrue(all(1 <= op.word_count <= 28 for op in programs))
        self.assertTrue(all((op.address & 31) + op.word_count <= 32 for op in programs))
        self.assertEqual(cpu.flash[:0x2200], original[:0x2200])
        self.assertEqual(cpu.flash[0x2300:], original[0x2300:])

    def test_firmware_rejects_bootloader_destinations_before_flash_command(self):
        cpu, host = self.loader(emulate_flash=True)
        original = cpu.flash.copy()
        for address in (0x0000, 0x0080, 0x3f00, 0x3ff0):
            host.controlWrite(0x21, 9, 0x0307, 0,
                              program_packet(address, [0], erase=True))
        self.assertEqual(cpu.flash, original)
        self.assertEqual(cpu.flash_operations, [])

    def test_erase_bit_is_ignored_when_not_at_page_start(self):
        cpu, host = self.loader(emulate_flash=True)
        cpu.flash[0x2210] = 0xffff
        original = cpu.flash.copy()
        host.controlWrite(0x21, 9, 0x0307, 0,
                          program_packet(0x2210, [0x1234], erase=True))
        self.assertEqual(cpu.flash[0x2210], 0x1234)
        original[0x2210] = 0x1234
        self.assertEqual(cpu.flash, original)
        self.assertEqual([op.command for op in cpu.flash_operations], [0x5a])

    def test_real_loader_program_boundary_truncation(self):
        cpu, host = self.loader(emulate_flash=True)
        cpu.flash[0x221c:0x2220] = [0xffff] * 4
        original = cpu.flash.copy()
        host.controlWrite(0x21, 9, 0x0307, 0,
                          program_packet(0x221c, list(range(28))))
        original[0x221c:0x2220] = list(range(4))
        self.assertEqual(cpu.flash, original)
        operation, = cpu.flash_operations
        self.assertEqual((operation.word_count, operation.requested_word_count), (4, 28))


if __name__ == '__main__':
    unittest.main()
