import os
import argparse
import errno
import importlib.util
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import warnings
from unittest.mock import Mock, call, patch

from e80_usb_gadget import (
    LoaderSession, validate_udc, handle_setup, configure_full_speed, parse_gpio_input,
    parse_usb_ram_initial_byte,
)
from sn8.simsn8 import EndpointStall
from sn8.simsn8e80 import UnsupportedHardware


class GPIOInputOptionTest(unittest.TestCase):
    def test_usb_ram_initial_byte_parser_and_validation(self):
        for text, expected in (('0x00', 0), ('0xa5', 165), ('255', 255)):
            self.assertEqual(parse_usb_ram_initial_byte(text), expected)
        for text in ('-1', '256', '0x100', 'unknown', '1.5'):
            with self.assertRaises(argparse.ArgumentTypeError):
                parse_usb_ram_initial_byte(text)
        for value in (-1, 256, '0', 1.5):
            with self.assertRaisesRegex(ValueError, 'usb_ram_initial_byte'):
                LoaderSession([], usb_ram_initial_byte=value)

    def test_unknown_boot_mode_rejected_before_loading_firmware(self):
        with self.assertRaisesRegex(ValueError, 'boot_mode'):
            LoaderSession([], boot_mode='pretend-app')

    def test_pin_assignment_parser(self):
        self.assertEqual(parse_gpio_input('P0.0=1'), (0, 0, 1))
        self.assertEqual(parse_gpio_input('P2.0=0'), (2, 0, 0))
        self.assertEqual(parse_gpio_input('P5.6=1'), (5, 6, 1))

    def test_invalid_pin_assignments_rejected(self):
        for text in ('P5.7=1', 'P3.0=1', 'P0.8=1', 'P0.0=2', 'P0=1', '0.0=1'):
            with self.subTest(text=text):
                with self.assertRaises(argparse.ArgumentTypeError):
                    parse_gpio_input(text)

    def test_conflicting_assignments_rejected_before_loading_firmware(self):
        with self.assertRaisesRegex(ValueError, 'Conflicting GPIO'):
            LoaderSession([], gpio_inputs=[(0, 0, 1), (0, 0, 0)])


class SessionTest(unittest.TestCase):
    def setUp(self):
        self.session = LoaderSession.__new__(LoaderSession)
        self.session.report = b'actual report'
        self.session.config = bytes(range(34))
        self.session.failed = False
        self.session.restart_pending = False
        self.session.host = Mock()

    def test_report_descriptor_is_cached_and_truncated(self):
        self.assertEqual(self.session.request(0x81, 6, 0x2200, 0, 6), b'actual')
        self.session.host.controlRead.assert_not_called()

    def test_hid_descriptor(self):
        self.assertEqual(self.session.request(0x81, 6, 0x2100, 0, 255),
                         bytes(range(18, 27)))

    def test_get_report_routes_to_cpu(self):
        self.session.host.controlRead.return_value = bytes(64)
        self.assertEqual(self.session.request(0xa1, 1, 0x307, 0, 64), bytes(64))
        self.session.host.controlRead.assert_called_once_with(0xa1, 1, 0x307, 0, 64)

    def test_set_report_routes_to_cpu(self):
        data = bytes([7, 1]) + bytes(62)
        self.session.request(0x21, 9, 0x307, 0, 64, data)
        self.session.host.controlWrite.assert_called_once_with(0x21, 9, 0x307, 0, data)

    def test_set_idle_routes_to_cpu(self):
        self.session.request(0x21, 0x0a, 0, 0, 0)
        self.session.host.controlWrite.assert_called_once_with(0x21, 0x0a, 0, 0, b'')

    def test_restart_and_alias_ack_before_scheduling_reset(self):
        for command in (0, 8):
            self.session.restart_pending = False
            self.session.host.reset_mock()
            data = bytes([7, command]) + bytes(62)
            self.session.request(0x21, 9, 0x307, 0, 64, data)
            self.session.host.controlWrite.assert_called_once_with(
                0x21, 9, 0x307, 0, data, finish=False)
            self.assertTrue(self.session.restart_pending)

    def test_pending_reset_rejects_subsequent_feature_requests(self):
        self.session.restart_pending = True
        with self.assertRaises(EndpointStall):
            self.session.request(0xa1, 1, 0x307, 0, 64)
        self.session.host.controlRead.assert_not_called()

    def test_wrong_interface_or_report_stalls(self):
        for value, index in ((0x307, 2), (0x207, 0)):
            with self.assertRaises(EndpointStall):
                self.session.request(0xa1, 1, value, index, 64)

    def test_short_out_rejected(self):
        with self.assertRaises(EndpointStall):
            self.session.request(0x21, 9, 0x307, 0, 64, b'\x07\x01')
        self.session.host.controlWrite.assert_not_called()

    def test_fault_latches_without_fabricating_response(self):
        self.session.host.controlRead.side_effect = UnsupportedHardware('MOVC')
        with self.assertLogs('e80-gadget', level='ERROR'):
            with self.assertRaises(EndpointStall):
                self.session.request(0xa1, 1, 0x307, 0, 64)
        self.assertTrue(self.session.failed)
        with self.assertRaises(EndpointStall):
            self.session.request(0xa1, 1, 0x307, 0, 64)
        self.assertEqual(self.session.host.controlRead.call_count, 1)


class SetupTest(unittest.TestCase):
    def setUp(self):
        self.session = Mock()
        self.ep0 = Mock()

    def test_rejected_no_data_out_stalls_without_premature_status_ack(self):
        self.session.request.side_effect = EndpointStall()
        with self.assertLogs('e80-gadget', level='WARNING'):
            handle_setup(self.session, self.ep0, 0x21, 0x0a, 0, 0, 0)
        self.ep0.read.assert_not_called()
        self.ep0.write.assert_not_called()
        self.ep0.halt.assert_called_once_with(0x21)
        self.session.request.assert_called_once_with(0x21, 0x0a, 0, 0, 0, b'')

    def test_successful_no_data_out_is_validated_before_ack(self):
        events = Mock()
        events.attach_mock(self.session, 'session')
        events.attach_mock(self.ep0, 'ep0')
        handle_setup(self.session, self.ep0, 0x21, 0x0a, 0, 0, 0)
        self.assertEqual(events.mock_calls, [
            call.session.request(0x21, 0x0a, 0, 0, 0, b''), call.ep0.read(0),
        ])

    def test_out_payload_is_read_before_dispatch(self):
        data = bytes([7, 1]) + bytes(62)
        self.ep0.read.return_value = data
        handle_setup(self.session, self.ep0, 0x21, 9, 0x307, 0, 64)
        self.ep0.read.assert_called_once_with(64)
        self.session.request.assert_called_once_with(0x21, 9, 0x307, 0, 64, data)
        self.ep0.write.assert_not_called()

    def test_full_out_hex_logged_before_firmware_fault(self):
        data = bytes(range(64))
        self.ep0.read.return_value = data
        self.session.request.side_effect = EndpointStall()
        with self.assertLogs('e80-gadget', level='INFO') as logs:
            handle_setup(self.session, self.ep0, 0x21, 9, 0x307, 0, 64)
        self.assertIn('OUT 64 bytes: ' + data.hex(), '\n'.join(logs.output))

    def test_full_in_hex_logged(self):
        self.session.request.return_value = bytes(range(64))
        with self.assertLogs('e80-gadget', level='INFO') as logs:
            handle_setup(self.session, self.ep0, 0xa1, 1, 0x307, 0, 64)
        self.assertIn('IN 64 bytes: ' + bytes(range(64)).hex(), '\n'.join(logs.output))

    def test_in_reply_is_written(self):
        self.session.request.return_value = b'reply'
        handle_setup(self.session, self.ep0, 0xa1, 1, 0x307, 0, 64)
        self.ep0.read.assert_not_called()
        self.ep0.write.assert_called_once_with(b'reply')

    def test_cancelled_halt_is_not_retried(self):
        self.session.request.side_effect = EndpointStall()
        self.ep0.halt.side_effect = ProcessLookupError(errno.ESRCH, 'No such process')
        with self.assertLogs('e80-gadget'):
            handle_setup(self.session, self.ep0, 0x21, 0x0a, 0, 0, 0)
        self.ep0.halt.assert_called_once()

    def test_cancelled_read_is_not_dispatched(self):
        self.ep0.read.side_effect = ProcessLookupError(errno.ESRCH, 'No such process')
        handle_setup(self.session, self.ep0, 0x21, 9, 0x307, 0, 64)
        self.session.request.assert_not_called()
        self.ep0.halt.assert_not_called()

    def test_other_io_errors_are_not_hidden(self):
        self.ep0.read.side_effect = OSError(errno.EIO, 'I/O error')
        with self.assertRaises(OSError):
            handle_setup(self.session, self.ep0, 0x21, 9, 0x307, 0, 64)


class ControllerTest(unittest.TestCase):
    def test_full_speed_is_written_to_only_our_gadget(self):
        with TemporaryDirectory() as directory:
            gadget = Path(directory) / 'sn8-e80-lab'
            function = gadget / 'functions/ffs.e80'
            function.mkdir(parents=True)
            (gadget / 'max_speed').write_text('super-speed')
            configure_full_speed(function)
            self.assertEqual((gadget / 'max_speed').read_text(), 'full-speed')
            with self.assertRaises(ValueError):
                configure_full_speed(Path(directory) / 'someone-else/functions/ffs.e80')

    def test_physical_or_path_names_rejected(self):
        for name in ('', '20980000.usb', '../dummy_udc.0', '/dummy_udc.0'):
            with self.assertRaises(ValueError):
                validate_udc(name)

    def test_missing_dummy_rejected(self):
        with TemporaryDirectory() as directory:
            with self.assertRaises(ValueError):
                validate_udc('dummy_udc.0', Path(directory))

    def test_driver_identity_checked(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            device = root / 'dummy_udc.0/device'
            device.mkdir(parents=True)
            (device / 'driver').symlink_to(root / 'physical')
            with self.assertRaises(ValueError):
                validate_udc('dummy_udc.0', root)
            (device / 'driver').unlink()
            (device / 'driver').symlink_to(root / 'dummy_udc')
            validate_udc('dummy_udc.0', root)


@unittest.skipUnless(importlib.util.find_spec('functionfs'), 'Install functionfs for serialization test')
class FunctionFSTest(unittest.TestCase):
    def make_session(self):
        session = Mock()
        session.device = bytes.fromhex('1201100100000040da0922d0020000000001')
        session.config = bytes.fromhex(
            '090222000101008032090400000103000000092100010001221800070581031000ff')
        return session

    def test_device_identity_uses_requested_name_and_firmware_ids(self):
        from e80_usb_gadget import make_gadget
        session = self.make_session()
        with patch('functionfs.gadget.Gadget') as gadget:
            make_gadget(session, 'dummy_udc.0', firmware_identity=False)
        options = gadget.call_args.kwargs
        self.assertEqual(options['lang_dict'], {0x409: {
            'manufacturer': 'A4Tech Co., Ltd.', 'product': 'USB Device',
        }})
        self.assertEqual(options['idVendor'], 0x09da)
        self.assertEqual(options['idProduct'], 0xd022)
        self.assertEqual(options['bcdUSB'], 0x0110)
        self.assertEqual(options['bcdDevice'], 2)
        function = options['config_list'][0]['function_list'][0]
        descriptors = function._getFunction.keywords['fs_list']
        self.assertEqual(b''.join(bytes(d) for d in descriptors), session.config[9:])
        self.assertNotIn('hs_list', function._getFunction.keywords)

    def test_raw_firmware_identity_has_no_synthetic_strings(self):
        from e80_usb_gadget import make_gadget
        with patch('functionfs.gadget.Gadget') as gadget:
            make_gadget(self.make_session(), 'dummy_udc.0')
        self.assertEqual(gadget.call_args.kwargs['lang_dict'], {})

    def test_full_speed_set_before_function_start(self):
        from e80_usb_gadget import make_gadget
        with patch('functionfs.gadget.Gadget') as gadget:
            make_gadget(self.make_session(), 'dummy_udc.0')
        function = gadget.call_args.kwargs['config_list'][0]['function_list'][0]
        with TemporaryDirectory() as directory:
            root = Path(directory) / 'sn8-e80-lab'
            path = root / 'functions/ffs.e80'
            path.mkdir(parents=True)
            (root / 'max_speed').write_text('super-speed')

            def start(*args, **kwargs):
                self.assertEqual((root / 'max_speed').read_text(), 'full-speed')

            with patch('functionfs.gadget.ConfigFunctionFFS.start', side_effect=start) as parent:
                function.start(str(path))
            parent.assert_called_once_with(str(path))

    def test_class_specific_descriptor_serializes(self):
        import functionfs
        import functionfs.ch9
        from e80_usb_gadget import descriptor_list
        raw = bytes.fromhex('090400000103000000092100010001221800070581031000ff')
        with warnings.catch_warnings():
            warnings.simplefilter('error', DeprecationWarning)
            descriptors = descriptor_list(raw, functionfs)
        serialized = functionfs.getDescsV2(0, fs_list=descriptors)
        self.assertTrue(bytes(serialized).endswith(raw))


USB_DUMP = os.environ.get('SN8_USB_DUMP') or os.environ.get('SN8_E80B_DUMP')


@unittest.skipUnless(USB_DUMP, 'Set SN8_USB_DUMP (J95 bridge) or SN8_E80B_DUMP')
class RealLoaderTest(unittest.TestCase):
    def test_private_session_and_programming(self):
        from boot_probe import load
        from e80_bootloader import program_packet
        flash = load(Path(USB_DUMP))
        original = flash.copy()
        session = LoaderSession(flash, emulate_flash=True)
        session.enable()
        session.request(0x21, 0x0a, 0, 0, 0)
        self.assertFalse(session.failed)
        data = program_packet(0x2200, [0x1234] * 16, erase=True)
        session.request(0x21, 9, 0x307, 0, 64, data)
        self.assertEqual(session.cpu.flash[0x2200:0x2210], [0x1234] * 16)
        self.assertEqual(flash, original)
        # Actual firmware GET_REPORT after a write, not a mocked echo.
        reply = session.request(0xa1, 1, 0x307, 0, 64)
        self.assertEqual(len(reply), 64)
        self.assertEqual(reply[:40], data[:40])
        session.enable()
        self.assertEqual(session.cpu.flash[0x2200:0x2210], [0x1234] * 16)


@unittest.skipUnless(os.environ.get('SN8_USB_DUMP'), 'Set SN8_USB_DUMP to the J95 dump')
class WorkshopCaptureTest(unittest.TestCase):
    """Initial real-hardware exchanges, capture SHA256 5d8f33d1...85d7487."""

    def session(self, **kwargs):
        from boot_probe import load
        session = LoaderSession(load(Path(os.environ['SN8_USB_DUMP'])), **kwargs)
        session.enable()
        return session

    def test_captured_descriptors_and_all_three_detection_replies(self):
        session = self.session()
        # Original capture frames 1-6, 11-12 and 39-40.
        self.assertEqual(session.device, bytes.fromhex('1201100100000040da0922d0020000000001'))
        self.assertEqual(session.config, bytes.fromhex(
            '090222000101008032090400000103000000092100010001221800070581031000ff'))
        self.assertEqual(session.report, bytes.fromhex(
            '0622ff0ae002a101850709a6150026ff007508953fb102c0'))
        session.request(0x21, 0x0a, 0, 0, 0)
        # Original frames 51-54, 63-66, 71-74.
        for command, payload in ((6, '0f4a'), (4, 'c31445e9'), (4, 'c31445e9')):
            report = (bytes([7, command]) + bytes(6)).ljust(64, b'\0')
            expected = (report[:8] + bytes.fromhex(payload)).ljust(64, b'\0')
            session.request(0x21, 9, 0x307, 0, 64, report)
            self.assertEqual(session.request(0xa1, 1, 0x307, 0, 64), expected)

    def test_first_captured_program_requires_explicit_flash_opt_in(self):
        # Original frame 75: first report immediately after detection.
        report = bytes.fromhex(
            '0701780100e00000ffff3900ffff1c940f4a00000000ffff25812581258125817d81258124811a81'
            '000000000000000000000000000000000000000000000000')
        self.assertEqual(len(report), 64)
        session = self.session()
        original = session.cpu.flash.copy()
        with self.assertLogs('e80-gadget', level='ERROR') as logs:
            with self.assertRaises(EndpointStall):
                session.request(0x21, 9, 0x307, 0, 64, report)
        self.assertIn('opt-in in-memory flash is disabled', '\n'.join(logs.output))
        self.assertEqual(session.cpu.flash, original)
        session = self.session(emulate_flash=True)
        session.request(0x21, 9, 0x307, 0, 64, report)
        self.assertEqual(session.cpu.flash[0x100:0x110], [
            int.from_bytes(report[i:i + 2], 'little') for i in range(8, 40, 2)
        ])

    def test_restart_invalid_marker_reenters_loader_without_losing_flash(self):
        session = self.session(emulate_flash=True)
        session.cpu.set_gpio_inputs(0, 0xa5)
        original = session.cpu.flash.copy()
        old_cpu = session.cpu
        session.request(0x21, 9, 0x307, 0, 64, bytes([7]) + bytes(63))
        self.assertTrue(session.restart_pending)
        session.cold_restart()
        self.assertIsNot(session.cpu, old_cpu)
        self.assertEqual(session.cpu.flash, original)
        self.assertEqual(session.phase, 'loader')
        self.assertEqual(session.cpu.pc, 0x26)
        self.assertFalse(session.failed)
        self.assertFalse(session.restart_pending)
        self.assertEqual(session.cpu.P0, 0xa5)

    def test_restart_valid_marker_preserves_flash_and_reports_application_blocker(self):
        session = self.session(emulate_flash=True)
        # Restore the original marker in private flash, representing commit.
        session.cpu.flash[0x100] = 0xa4a4
        original = session.cpu.flash.copy()
        session.request(0x21, 9, 0x307, 0, 64, bytes([7]) + bytes(63))
        with self.assertLogs('e80-gadget', level='ERROR') as logs:
            with self.assertRaisesRegex(UnsupportedHardware, 'GPIO P0 input mask 0x01'):
                session.cold_restart()
        self.assertIn('application-starting', '\n'.join(logs.output))
        self.assertEqual(session.cpu.flash, original)
        self.assertEqual(session.cpu.flash[0x100], 0xa4a4)
        self.assertEqual(session.cpu.pc, 0x1b6f)
        self.assertEqual(session.cpu.P0W, 0)
        self.assertEqual(session.cpu.P1W, 0)
        self.assertTrue(session.failed)
        self.assertFalse(session.restart_pending)

    def test_explicit_lab_inputs_survive_restart_and_pass_gpio_startup(self):
        assumptions = [parse_gpio_input(text) for text in
                       ('P0.0=1', 'P0.3=1', 'P2.0=1', 'P5.4=1', 'P5.5=1')]
        with self.assertLogs('e80-gadget') as logs:
            session = self.session(emulate_flash=True, gpio_inputs=assumptions,
                                   high_clock_divider=4, usb_ram_initial_byte=0xa5)
            session.cpu.flash[0x100] = 0xa4a4
            original = session.cpu.flash.copy()
            session.request(0x21, 9, 0x307, 0, 64, bytes([7]) + bytes(63))
            session.cold_restart()
        self.assertIn('not established by USB capture', '\n'.join(logs.output))
        self.assertEqual(session.cpu.flash, original)
        self.assertEqual(session.cpu._gpio_inputs[0][1] & 9, 9)
        self.assertEqual(session.cpu._gpio_inputs[5][1] & 0x30, 0x30)
        self.assertEqual(session.cpu.high_clock_divider, 4)
        self.assertEqual(session.cpu.TC1M, 0xa4)
        self.assertEqual(session.cpu.usb_ram_initial_byte, 0xa5)
        self.assertEqual(session.cpu.ram[0x560:0x590], [0xa5] * 48)
        self.assertEqual(session.phase, 'application')
        self.assertEqual(session.device[8:12], bytes.fromhex('da09451d'))
        self.assertFalse(session.failed)
        self.assertFalse(session.restart_pending)

    def test_normal_boot_preserves_original_marker_and_runs_application(self):
        from boot_probe import load
        flash = load(Path(os.environ['SN8_USB_DUMP']))
        session = LoaderSession(flash, boot_mode='normal')
        self.assertEqual(session.flash, flash)
        self.assertIsNone(session.device)
        with self.assertLogs('e80-gadget') as logs:
            with self.assertRaisesRegex(UnsupportedHardware, 'GPIO P0 input mask 0x01'):
                session.boot_normal()
        self.assertIn('last instruction 1b6e: B0BTS1 P0.0', '\n'.join(logs.output))
        self.assertEqual(session.phase, 'application-starting')
        self.assertEqual(session.cpu.flash, flash)
        self.assertEqual(session.cpu.flash[0x100], 0xa4a4)
        self.assertFalse(session.restart_pending)
        with self.assertRaises(EndpointStall):
            session.request(0x81, 6, 0x2200, 0, 24)

    def test_normal_boot_with_lab_inputs_and_clock_reaches_application_usb(self):
        from boot_probe import load
        assumptions = [parse_gpio_input(text) for text in
                       ('P0.0=1', 'P0.3=1', 'P2.0=1', 'P5.4=1', 'P5.5=1')]
        flash = load(Path(os.environ['SN8_USB_DUMP']))
        session = LoaderSession(flash, boot_mode='normal', gpio_inputs=assumptions,
                                high_clock_divider=4)
        with self.assertLogs('e80-gadget'):
            session.boot_normal()
        self.assertEqual(session.cpu.flash, flash)
        self.assertEqual(session.phase, 'application')
        self.assertEqual(session.cpu.flash_operations, [])
        self.assertEqual(session.cpu.TC1M, 0xa4)
        self.assertEqual(session.cpu.ram[0xbe], 0x7d)
        self.assertTrue(session.cpu.FUDE)
        self.assertEqual(session.cpu.UCFG & 0x31, 0x31)
        self.assertEqual(session.device, bytes.fromhex('1201100100000040da09451d360001020001'))
        self.assertEqual({i: len(report) for i, report in session.reports.items()},
                         {0: 64, 1: 58, 2: 133})
        self.assertEqual(session.strings, {1: 'COMPANY ', 2: 'USB Device '})
        session.enable()
        for interface in range(3):
            session.request(0x21, 0x0a, 0, interface, 0)
            self.assertEqual(session.request(0x81, 6, 0x2200, interface, 255),
                             session.reports[interface])
            self.assertEqual(session.request(0x81, 6, 0x2100, interface, 9),
                             session.hid_descriptors[interface])
        session.request(0x21, 9, 0x200, 0, 1, b'\0')
        self.assertTrue(session.configured)
        self.assertFalse(session.failed)
        self.assertEqual(session.cpu.flash, flash)

    def test_normal_boot_without_clock_ratio_fails_at_timer_enable(self):
        from boot_probe import load
        assumptions = [parse_gpio_input(text) for text in
                       ('P0.0=1', 'P0.3=1', 'P2.0=1', 'P5.4=1', 'P5.5=1')]
        session = LoaderSession(load(Path(os.environ['SN8_USB_DUMP'])),
                                boot_mode='normal', gpio_inputs=assumptions)
        with self.assertLogs('e80-gadget'):
            with self.assertRaisesRegex(UnsupportedHardware, '--high-clock-divider'):
                session.boot_normal()
        self.assertEqual(session.cpu.TC1M, 0x24)

    def test_normal_boot_invalid_marker_naturally_selects_recovery(self):
        from boot_probe import load
        flash = load(Path(os.environ['SN8_USB_DUMP']))
        flash[0x100] &= 0xff00
        session = LoaderSession(flash, boot_mode='normal')
        session.boot_normal()
        self.assertEqual(session.cpu.flash, flash)
        self.assertEqual(session.flash, flash)
        self.assertEqual(session.boot_mode, 'loader')
        self.assertEqual(session.phase, 'loader')
        self.assertEqual(session.device[8:12], bytes.fromhex('da0922d0'))


if __name__ == '__main__':
    unittest.main()
