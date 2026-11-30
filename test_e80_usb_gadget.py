import os
import importlib.util
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from e80_usb_gadget import LoaderSession, validate_udc
from sn8.simsn8 import EndpointStall
from sn8.simsn8e80 import UnsupportedHardware


class SessionTest(unittest.TestCase):
    def setUp(self):
        self.session = LoaderSession.__new__(LoaderSession)
        self.session.report = b'actual report'
        self.session.config = bytes(range(34))
        self.session.failed = False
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

    def test_reject_restart_and_alias(self):
        for command in (0, 8):
            with self.assertRaises(EndpointStall):
                self.session.request(0x21, 9, 0x307, 0, 64,
                                     bytes([7, command]) + bytes(62))
        self.session.host.controlWrite.assert_not_called()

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


class ControllerTest(unittest.TestCase):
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
    def test_class_specific_descriptor_serializes(self):
        import functionfs
        import functionfs.ch9
        from e80_usb_gadget import descriptor_list
        raw = bytes.fromhex('090400000103000000092100010001221800070581031000ff')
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


if __name__ == '__main__':
    unittest.main()
