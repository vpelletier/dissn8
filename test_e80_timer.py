"""TC1 basic timer: manual 8.5, measured in instruction cycles, not wall time."""
import unittest

from sn8.simsn8e80 import UnsupportedHardware
from test_e80 import cpu_for


class T0Test(unittest.TestCase):
    def test_prescalers_and_overflow(self):
        for rate in range(8):
            with self.subTest(rate=rate):
                cpu = cpu_for()
                cpu.write(0xb4, 255)
                cpu.write(0xb3, 0x80 | rate << 4)
                for _ in range((256 >> rate) - 1):
                    cpu.tic()
                self.assertEqual(cpu.read(0xb4), 255)
                cpu.tic()
                self.assertEqual(cpu.read(0xb4), 0)
                self.assertEqual(cpu.INTRQ0 & 0x80, 0x80)


class TC2Test(unittest.TestCase):
    def test_explicit_ignore_pwm_for_all_three_timers(self):
        cpu = cpu_for()
        cpu.ignore_pwm_output = True
        for mode, counter in ((0xb8, 0xb9), (0xbc, 0xbd), (0xc0, 0xc1)):
            cpu.write(mode, 0xf1)
            cpu.tic()
            self.assertGreater(cpu.read(counter), 0)
        cpu.reset()
        self.assertTrue(cpu.ignore_pwm_output)

    def test_reload_and_irq(self):
        cpu = cpu_for()
        cpu.write(0xc1, 254)
        cpu.write(0xc2, 42)
        cpu.write(0xc0, 0xf0)
        cpu.tic()
        self.assertEqual(cpu.read(0xc1), 255)
        cpu.tic()
        self.assertEqual(cpu.read(0xc1), 42)
        self.assertEqual(cpu.INTRQ1 & 8, 8)
        with self.assertRaisesRegex(UnsupportedHardware, 'write-only'):
            cpu.read(0xc2)

    def test_pwm_and_high_clock_guard(self):
        cpu = cpu_for()
        cpu.write(0xc0, 0x70)
        for mode in (0xf1, 0xf4):
            with self.assertRaises(UnsupportedHardware):
                cpu.write(0xc0, mode)
            self.assertEqual(cpu.read(0xc0), 0x70)


class TC0Test(unittest.TestCase):
    def test_basic_overflow_and_reload(self):
        cpu = cpu_for()
        cpu.write(0xb9, 254)
        cpu.write(0xba, 10)
        cpu.write(0xb8, 0xf0)
        cpu.tic()
        self.assertEqual(cpu.read(0xb9), 255)
        cpu.tic()
        self.assertEqual(cpu.read(0xb9), 10)
        self.assertEqual(cpu.INTRQ1 & 2, 2)
        with self.assertRaisesRegex(UnsupportedHardware, 'write-only'):
            cpu.read(0xba)

    def test_unsupported_modes_fail_without_enabling(self):
        cpu = cpu_for()
        cpu.write(0xb8, 0x70)
        for mode in (0xf1, 0xf8):
            with self.assertRaises(UnsupportedHardware):
                cpu.write(0xb8, mode)
            self.assertEqual(cpu.read(0xb8), 0x70)


class TC1Test(unittest.TestCase):
    def test_reset_and_disabled_count(self):
        cpu = cpu_for()
        self.assertEqual((cpu.TC1M, cpu.TC1C, cpu.TC1D), (0, 0, 0))
        self.assertEqual(cpu.ram[0xbe], 0)
        cpu.TC1C = 0x7d
        for _ in range(256):
            cpu.tic()
        self.assertEqual(cpu.TC1C, 0x7d)
        self.assertEqual(cpu.INTRQ1, 0)

    def test_all_cpu_prescalers(self):
        for rate in range(8):
            with self.subTest(rate=rate):
                cpu = cpu_for()
                cpu.TC1M = 0x80 | rate << 4
                divisor = 128 >> rate
                for _ in range(divisor - 1):
                    cpu.tic()
                self.assertEqual(cpu.TC1C, 0)
                cpu.tic()
                self.assertEqual(cpu.TC1C, 1)

    def test_all_high_clock_dividers_and_prescalers(self):
        for divider in (1, 2, 4, 8):
            for rate in range(8):
                with self.subTest(divider=divider, rate=rate):
                    cpu = cpu_for(high_clock_divider=divider)
                    cpu.TC1M = 0x84 | rate << 4
                    for cycle in range(1, 17):
                        cpu.tic()
                        self.assertEqual(cpu.TC1C, cycle * divider // (128 >> rate))

    def test_high_clock_requires_explicit_ratio_before_enable(self):
        cpu = cpu_for()
        cpu.TC1M = 0x24  # Configuration is allowed while disabled.
        with self.assertRaisesRegex(UnsupportedHardware, '--high-clock-divider'):
            cpu.TC1M = 0xa4
        self.assertEqual(cpu.TC1M, 0x24)
        cpu.tic()
        self.assertEqual(cpu.TC1C, 0)

    def test_invalid_clock_configuration(self):
        for divider in (0, 3, 16):
            with self.subTest(divider=divider):
                with self.assertRaisesRegex(ValueError, 'high_clock_divider'):
                    cpu_for(high_clock_divider=divider)

    def test_reload_and_sticky_irq_independent_of_interrupt_enable(self):
        cpu = cpu_for()
        cpu.TC1C = 254
        cpu.TC1R = 0x7d
        cpu.TC1M = 0xf0
        cpu.INTRQ1 = 0x20
        cpu.tic()
        self.assertEqual((cpu.TC1C, cpu.INTRQ1), (255, 0x20))
        cpu.tic()
        self.assertEqual((cpu.TC1C, cpu.INTRQ1), (0x7d, 0x24))
        cpu.tic()
        self.assertEqual((cpu.TC1C, cpu.INTRQ1), (0x7e, 0x24))
        cpu.INTRQ1 = 0x20
        cpu.tic()
        self.assertEqual(cpu.INTRQ1, 0x20)

    def test_reload_write_only_and_buffered_until_overflow(self):
        cpu = cpu_for()
        cpu.TC1C = 254
        cpu.TC1R = 10
        cpu.TC1M = 0xf0
        cpu.tic()
        cpu.TC1R = 20
        self.assertEqual(cpu.TC1C, 255)
        with self.assertRaisesRegex(UnsupportedHardware, 'write-only'):
            cpu.read(0xbe)
        cpu.tic()
        self.assertEqual(cpu.TC1C, 20)

    def test_multiple_overflows_in_one_cpu_cycle(self):
        cpu = cpu_for(high_clock_divider=8)
        cpu.TC1C = 255
        cpu.TC1R = 254
        cpu.TC1M = 0xf4
        cpu.tic()
        self.assertEqual(cpu.TC1C, 255)
        self.assertEqual(cpu.INTRQ1 & 4, 4)

    def test_enabled_timer_irq_dispatches_at_next_instruction_boundary(self):
        cpu = cpu_for()
        cpu.TC1C = 255
        cpu.TC1M = 0xf0
        cpu.INTEN1 = 4
        cpu.FGIE = 1
        cpu.tic()
        self.assertEqual(cpu.INTRQ1 & 4, 4)
        self.assertEqual(cpu.pc, 0)
        cpu.step()
        self.assertEqual(cpu.pc, 0x12)

    def test_pwm_enable_rejected_without_corrupting_mode(self):
        cpu = cpu_for()
        cpu.TC1D = 128
        cpu.TC1M = 3
        for mode in (0x81, 0x83):
            with self.assertRaisesRegex(UnsupportedHardware, 'TC1 PWM'):
                cpu.TC1M = mode
            self.assertEqual(cpu.TC1M, 3)

    def test_disable_reset_and_counter_write_clear_functional_phase(self):
        cpu = cpu_for(high_clock_divider=4)
        cpu.TC1M = 0xe0  # Fcpu/2
        cpu.tic()
        cpu.TC1C = 100
        cpu.tic()
        self.assertEqual(cpu.TC1C, 100)
        cpu.tic()
        self.assertEqual(cpu.TC1C, 101)
        cpu.TC1M = 0x60
        cpu.tic()
        cpu.tic()
        self.assertEqual(cpu.TC1C, 101)
        cpu.TC1M = 0xe0
        cpu.tic()
        cpu.reset()
        self.assertEqual(cpu._tc1_phase, 0)
        self.assertEqual(cpu.high_clock_divider, 4)
        self.assertEqual((cpu.TC1M, cpu.TC1C, cpu.ram[0xbe], cpu.TC1D), (0, 0, 0, 0))

    def test_reserved_mode_bit_masked(self):
        cpu = cpu_for()
        cpu.TC1M = 8
        self.assertEqual(cpu.TC1M, 0)

    def test_real_instruction_cycles_drive_timer(self):
        cpu = cpu_for()
        cpu.flash[:3] = [0x0000, 0x8002, 0x0000]  # NOP, two-cycle JMP, NOP.
        cpu.TC1M = 0xf0
        cpu.step()
        self.assertEqual(cpu.TC1C, 1)
        cpu.step()
        self.assertEqual(cpu.TC1C, 3)


if __name__ == '__main__':
    unittest.main()
