"""IRQ, host-driven application USB and deferred interrupt endpoint ACKs."""
import errno
import importlib.util
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from boot_probe import load
from e80_usb_gadget import LoaderSession, make_gadget, parse_gpio_input
from sn8.simsn8 import EndpointNAK, EndpointStall
from sn8.simsn8e80 import ApplicationHost, UnsupportedHardware
from test_e80 import cpu_for


STARTUP_PINS = ('P0.0=1', 'P0.3=1', 'P2.0=1', 'P5.4=1', 'P5.5=1')
RUN_PINS = STARTUP_PINS + ('P5.2=1', 'P5.3=1', 'P1.4=1', 'P1.0=1',
                           'P1.1=1', 'P1.2=1', 'P1.5=1')


class InterruptTest(unittest.TestCase):
    def test_vector_map_and_priority(self):
        for bank, bits, base in ((0, 8, 8), (1, 7, 0x10)):
            for bit in range(bits):
                cpu = cpu_for()
                cpu.write(0x97 + bank, 1 << bit)
                cpu.write(0x99 + bank, 1 << bit)
                cpu.FGIE = 1
                cpu.step()
                self.assertEqual(cpu.pc, base + bit)
                self.assertFalse(cpu.FGIE)
        cpu = cpu_for()
        cpu.INTRQ0 = cpu.INTEN0 = 0xf0
        cpu.INTRQ1 = cpu.INTEN1 = 0x7f
        cpu.FGIE = 1
        cpu.step()
        self.assertEqual(cpu.pc, 0x0c)

    def test_reti_restores_accumulator_working_registers_and_exact_pc(self):
        cpu = cpu_for()
        cpu.A = 0x56
        cpu.ram[0x80:0x90] = list(range(16))
        cpu.RBANK = 2
        before = cpu.ram[0x80:0x90].copy()
        cpu.pc = 0x321
        cpu.INTRQ0 = cpu.INTEN0 = 0x10
        cpu.FGIE = 1
        cpu.step()
        self.assertEqual(cpu._stack_depth, 1)
        self.assertEqual(cpu.STK0L, 0x21)
        self.assertEqual(cpu.STK0H, 3)
        cpu.A = 0x99
        cpu.ram[0x80:0x90] = [0xff] * 16
        cpu.INTRQ0 = 0
        cpu.flash[0x0c] = 0x0f00
        cpu.step()
        self.assertEqual(cpu.A, 0x56)
        self.assertEqual(cpu.ram[0x80:0x90], before)
        self.assertEqual(cpu.pc, 0x321)
        self.assertEqual(cpu._stack_depth, 0)
        self.assertTrue(cpu.FGIE)
        self.assertIsNone(cpu._irq_context)

    def test_disabled_irq_stays_pending(self):
        cpu = cpu_for()
        cpu.flash[0] = 0
        cpu.INTRQ0 = 0x10
        cpu.FGIE = 1
        cpu.step()
        self.assertEqual(cpu.pc, 1)
        self.assertEqual(cpu.INTRQ0, 0x10)

    def test_irq_does_not_split_multi_cycle_jump(self):
        cpu = cpu_for()
        cpu.flash[0] = 0x8123
        cpu.FGIE = 1
        cpu.TC1C = 255
        cpu.TC1M = 0xf0
        cpu.INTEN1 = 4
        cpu.step()
        self.assertEqual(cpu.pc, 0x123)
        self.assertEqual(cpu.cycle_count, 2)
        cpu.step()
        self.assertEqual(cpu.pc, 0x12)
        self.assertEqual(cpu.STK0L, 0x23)

    def test_pending_irq_reenters_only_after_reti(self):
        cpu = cpu_for()
        cpu.flash[0x0c] = 0x0f00
        cpu.FGIE = 1
        cpu.INTRQ0 = cpu.INTEN0 = 0x10
        cpu.step()
        cpu.step()
        self.assertEqual(cpu.pc, 0)
        cpu.step()
        self.assertEqual(cpu.pc, 0x0c)

    def test_unsupported_nested_and_invalid_reti_fail(self):
        cpu = cpu_for()
        with self.assertRaisesRegex(UnsupportedHardware, 'RETI'):
            cpu.reti()
        cpu.FGIE = 1
        cpu.INTRQ0 = cpu.INTEN0 = 0x10
        cpu.step()
        cpu.FGIE = 1
        with self.assertRaisesRegex(UnsupportedHardware, 'Nested'):
            cpu.step()

    def test_retlw_returns_literal_without_changing_flags(self):
        cpu = cpu_for()
        cpu.PFLAG = 7
        cpu.flash[0] = 0xc002
        cpu.flash[2] = 0x3f42
        cpu.step()
        cpu.step()
        self.assertEqual((cpu.A, cpu.pc, cpu.PFLAG, cpu._stack_depth), (0x42, 1, 7, 0))


class EndpointTest(unittest.TestCase):
    def setUp(self):
        self.cpu = cpu_for()
        self.cpu.UCFG = 0x31
        self.cpu.UDA = 0x80
        self.cpu.EP2FIFO_ADDR = 0x48
        self.cpu.EP3FIFO_ADDR = 0x50
        self.cpu.EP4FIFO_ADDR = 0x90
        self.cpu.USB_INT_EN = 0x38

    def test_deferred_ack_and_fifo_mapping(self):
        cpu = self.cpu
        for endpoint, base in ((1, 0x540), (2, 0x548), (3, 0x550)):
            cpu.write(0xd5 + endpoint * 2, 0xa0)
            cpu.write(0xd6 + endpoint * 2, 3)
            cpu.ram[base:base + 3] = list(b'abc')
            self.assertEqual(cpu.usb.peek_in(endpoint), b'abc')
            self.assertTrue(cpu.read(0xd5 + endpoint * 2) & 0x20)
            cpu.usb.complete_in(endpoint, b'abc')
            self.assertFalse(cpu.read(0xd5 + endpoint * 2) & 0x20)
        self.assertEqual(cpu.EP_ACK, 7)
        self.assertEqual(cpu.UTOGGLE, 7)
        self.assertTrue(cpu.FUSBIRQ)

    def test_nak_flag_and_stall(self):
        cpu = self.cpu
        cpu.UE1R = 0x80
        with self.assertRaises(EndpointNAK):
            cpu.usb.recv(1)
        self.assertEqual(cpu.EP_NAK, 1)
        self.assertTrue(cpu.FUSBIRQ)
        cpu.UE1R = 0xc0
        with self.assertRaises(EndpointStall):
            cpu.usb.recv(1)

    def test_fifo_bounds_and_changed_outstanding_packet_fail(self):
        cpu = self.cpu
        cpu.UE1R, cpu.UE1R_C = 0xa0, 9  # EP2 begins only 8 bytes later.
        with self.assertRaisesRegex(UnsupportedHardware, 'FIFO'):
            cpu.usb.peek_in(1)
        cpu.UE1R_C = 1
        cpu.ram[0x540] = 0x42
        with self.assertRaisesRegex(UnsupportedHardware, 'changed'):
            cpu.usb.complete_in(1, b'a')
        self.assertEqual(cpu.EP_ACK, 0)

    def test_out_direction_and_iso_guard(self):
        cpu = self.cpu
        cpu.UE1R, cpu.UEPDIR = 0xa0, 1
        with self.assertRaises(EndpointNAK):
            cpu.usb.recv(1)
        cpu.usb.send(1, b'ab')
        self.assertEqual(cpu.ram[0x540:0x542], list(b'ab'))
        self.assertEqual(cpu.UE1R_C, 2)
        self.assertEqual(cpu.EP_ACK, 1)
        cpu.UEPISO = 1
        with self.assertRaisesRegex(UnsupportedHardware, 'Isochronous'):
            cpu.usb.send(1, b'')

    def test_sof_frame_and_irq(self):
        cpu = self.cpu
        cpu.usb.sof(2047)
        self.assertEqual((cpu.UFRMNO_H, cpu.UFRMNO_L), (7, 255))
        self.assertEqual(cpu.USTATUS1 & 0x10, 0x10)
        self.assertTrue(cpu.FUSBIRQ)
        with self.assertRaises(ValueError):
            cpu.usb.sof(2048)
        with self.assertRaises(UnsupportedHardware):
            cpu.UFRMNO_L = 1

    def test_host_operations_remain_bounded(self):
        cpu = self.cpu
        host = ApplicationHost(cpu, max_steps=8)
        cpu.flash[:16] = [0] * 16
        with self.assertRaises(TimeoutError):
            host.reset()


@unittest.skipUnless(os.environ.get('SN8_USB_DUMP'), 'Set SN8_USB_DUMP to J95')
class ApplicationTest(unittest.TestCase):
    def session(self, pins=STARTUP_PINS):
        with self.assertLogs('e80-gadget'):
            session = LoaderSession(load(Path(os.environ['SN8_USB_DUMP'])),
                                    boot_mode='normal', high_clock_divider=4,
                                    gpio_inputs=[parse_gpio_input(text) for text in pins])
            session.boot_normal()
        return session

    def test_runtime_unknown_input_still_fails_and_latches(self):
        session = self.session()
        session.enable()
        with self.assertLogs('e80-gadget'):
            with self.assertRaisesRegex(UnsupportedHardware, 'GPIO P5 input mask 0x04'):
                for _ in range(20):
                    session.advance_frame(2000)
        self.assertTrue(session.failed)
        with self.assertRaises(EndpointStall):
            session.request(0x21, 0x0a, 0, 0, 0)
        with self.assertRaisesRegex(UnsupportedHardware, 'fault is latched'):
            session.enable()

    def test_functional_frames_with_explicit_additional_inputs(self):
        session = self.session(RUN_PINS)
        session.enable()
        original = session.cpu.flash.copy()
        for _ in range(100):
            session.advance_frame(2000)
        self.assertFalse(session.failed)
        self.assertEqual(session.cpu.flash, original)
        self.assertEqual(session.cpu.UFRMNO_L, 100)
        self.assertIsNone(session.cpu._irq_context)
        session.enable()  # Reconfigure without forcing the loader marker.
        self.assertEqual(session.cpu.flash[0x100], 0xa4a4)
        self.assertTrue(session.configured)

    @unittest.skipUnless(importlib.util.find_spec('functionfs'), 'functionfs optional')
    def test_gadget_identity_and_deferred_in_callbacks_without_usb(self):
        session = self.session()
        with patch('functionfs.gadget.Gadget') as gadget:
            make_gadget(session, 'dummy_udc.0')
        options = gadget.call_args.kwargs
        self.assertEqual((options['idVendor'], options['idProduct']), (0x09da, 0x1d45))
        self.assertEqual(options['lang_dict'],
                         {0x409: {'manufacturer': 'COMPANY ', 'product': 'USB Device '}})
        config_function, = options['config_list'][0]['function_list']
        function_class = config_function._getFunction.func
        function = function_class.__new__(function_class)
        endpoint_class = function.getEndpointClass(True, SimpleNamespace(bEndpointAddress=0x81))
        fake_file = SimpleNamespace(pending=True, pending_epoch=session.usb_epoch)
        session.cpu.usb.complete_in = Mock()
        endpoint_class.onComplete(fake_file, [], b'abc', -errno.ESHUTDOWN)
        self.assertFalse(fake_file.pending)
        session.cpu.usb.complete_in.assert_not_called()
        endpoint_class.onComplete(fake_file, [], b'abc', 3)
        session.cpu.usb.complete_in.assert_not_called()  # Not configured yet.
        session.configured = True
        endpoint_class.onComplete(fake_file, [], b'abc', 3)
        session.cpu.usb.complete_in.assert_called_once_with(1, b'abc')
        session.usb_epoch += 1
        endpoint_class.onComplete(fake_file, [], b'abc', 3)
        session.cpu.usb.complete_in.assert_called_once()  # Stale completion cannot ACK new firmware state.
        with self.assertRaisesRegex(ValueError, 'Short'):
            endpoint_class.onComplete(fake_file, [], b'abc', 2)
        endpoint_class.onSubmitEAGAIN(fake_file, [], b'abc')
        self.assertFalse(fake_file.pending)

        endpoints = {address: SimpleNamespace(pending=False, submit=Mock())
                     for address in (0x81, 0x82, 0x83)}
        function.getEndpointByAddress = endpoints.__getitem__
        session.advance_frame = Mock()

        def peek(number):
            if number == 1:
                return b'abc'
            raise EndpointNAK

        session.cpu.usb.peek_in = Mock(side_effect=peek)
        session.cpu.usb.complete_in.reset_mock()
        function.pump()
        endpoints[0x81].submit.assert_called_once_with([bytearray(b'abc')], user_data=b'abc')
        self.assertTrue(endpoints[0x81].pending)
        session.cpu.usb.complete_in.assert_not_called()
        function.pump()  # No duplicate while the first AIO transfer is pending.
        endpoints[0x81].submit.assert_called_once()
        endpoints[0x81].pending = False
        session.cpu.usb.peek_in.side_effect = UnsupportedHardware('uninitialized USB SRAM')
        with self.assertLogs('e80-gadget', level='ERROR') as logs:
            with self.assertRaisesRegex(UnsupportedHardware, 'uninitialized'):
                function.pump()
        self.assertTrue(session.failed)
        self.assertIn('application CPU fault latched', '\n'.join(logs.output))
        endpoints[0x81].submit.assert_called_once()  # No invented packet was queued.


if __name__ == '__main__':
    unittest.main()
