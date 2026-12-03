"""E80B digital GPIO subset, manual 7.2-7.4; no board inputs assumed."""
import unittest

from test_e80 import cpu_for
from test_boot_probe import image
from sn8.simsn8e80 import UnsupportedHardware


class GPIOTest(unittest.TestCase):
    def test_configuration_reset_and_masks(self):
        cpu = cpu_for()
        for port, mask in ((0, 0xff), (1, 0xff), (2, 0xfe), (4, 0xff), (5, 0x7f)):
            for suffix in ('M', 'UR'):
                name = 'P%i%s' % (port, suffix)
                self.assertEqual(getattr(cpu, name), 0)
                setattr(cpu, name, 0xff)
                self.assertEqual(getattr(cpu, name), mask)
        cpu.reset()
        self.assertEqual(cpu.P0M, 0)
        self.assertEqual(cpu.P5UR, 0)

    def test_output_latch_and_direction(self):
        cpu = cpu_for()
        cpu.P0 = 0xa5  # Preload while all pins are input.
        self.assertEqual(cpu.ram[0xa5], 0xa5)
        with self.assertRaisesRegex(UnsupportedHardware, 'GPIO P0 input'):
            _ = cpu.P0
        cpu.P0M = 0xff
        self.assertEqual(cpu.P0, 0xa5)

    def test_unknown_inputs_do_not_default_to_latch(self):
        cpu = cpu_for()
        cpu.P0 = 0xff
        with self.assertRaisesRegex(UnsupportedHardware, 'unspecified'):
            _ = cpu.P0

    def test_pullup_requires_explicitly_unconnected_pin(self):
        cpu = cpu_for()
        cpu.P0UR = 0xff
        with self.assertRaisesRegex(UnsupportedHardware, 'unspecified'):
            _ = cpu.P0
        cpu.set_gpio_floating(0)
        self.assertEqual(cpu.P0, 0xff)
        cpu.P0UR = 0xfe
        with self.assertRaisesRegex(UnsupportedHardware, 'mask 0x01'):
            _ = cpu.P0

    def test_external_low_overrides_pullup(self):
        cpu = cpu_for()
        cpu.P0UR = 0xff
        cpu.set_gpio_floating(0)
        cpu.set_gpio_inputs(0, 0, 1)
        self.assertEqual(cpu.P0, 0xfe)

    def test_mixed_inputs_and_outputs(self):
        cpu = cpu_for()
        cpu.P0 = 0x0a
        cpu.P0M = 0x0f
        cpu.set_gpio_inputs(0, 0xa0, 0xf0)
        self.assertEqual(cpu.P0, 0xaa)

    def test_reset_clears_latch_preserves_board_drive(self):
        cpu = cpu_for()
        cpu.set_gpio_inputs(0, 0xa5)
        cpu.P0M = 0xff
        cpu.P0 = 0xa5
        cpu.reset()
        self.assertEqual(cpu.ram[0xa5], 0)
        self.assertEqual(cpu.P0M, 0)
        self.assertEqual(cpu.P0, 0xa5)

    def test_input_only_p20_and_absent_p57(self):
        cpu = cpu_for()
        cpu.P2 = 0xff
        cpu.P2M = 0xff
        self.assertEqual(cpu.P2M, 0xfe)
        self.assertEqual(cpu.ram[0xa7], 0xfe)
        cpu.set_gpio_inputs(2, 1, 1)
        self.assertEqual(cpu.P2, 0xff)
        cpu.P5M = 0xff
        cpu.P5 = 0xff
        self.assertEqual(cpu.P5, 0x7f)

    def test_output_contention_is_explicit(self):
        cpu = cpu_for()
        cpu.P0M = 0xff
        cpu.P0 = 0
        cpu.set_gpio_inputs(0, 1, 1)
        with self.assertRaisesRegex(UnsupportedHardware, 'contention'):
            _ = cpu.P0

    def test_bit_write_does_not_sample_unknown_neighbors(self):
        flash = image()
        flash[:2] = [0x68a5, 0x60a5]  # B0BSET/B0BCLR P0.0
        cpu = cpu_for(flash)
        cpu.step()
        self.assertEqual(cpu.ram[0xa5], 1)
        cpu.step()
        self.assertEqual(cpu.ram[0xa5], 0)

    def test_bit_test_reads_only_selected_pin(self):
        flash = image()
        flash[0] = 0x78a5  # B0BTS1 P0.0
        cpu = cpu_for(flash)
        cpu.set_gpio_inputs(0, 1, 1)
        cpu.step()
        self.assertEqual(cpu.pc, 2)

    def test_bit_test_output_ignores_input_neighbors(self):
        flash = image()
        flash[0] = 0x70a5  # B0BTS0 P0.0
        cpu = cpu_for(flash)
        cpu.P0M = 1
        cpu.step()
        self.assertEqual(cpu.pc, 2)

    def test_bad_environment_values_rejected(self):
        cpu = cpu_for()
        for port, value, mask in ((3, 0, 255), (0, -1, 255), (0, 256, 255), (0, 0, 256)):
            with self.assertRaises(ValueError):
                cpu.set_gpio_inputs(port, value, mask)


if __name__ == '__main__':
    unittest.main()
