"""The optional private browser helper must not break clean HTTP-only installations."""
from pathlib import Path
import os
import socket
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))
import xianyu_browser_session as adapter


class LoginTransportContracts(unittest.TestCase):
    def test_missing_helper_keeps_original_official_http_transport(self):
        with tempfile.TemporaryDirectory() as work, patch.object(adapter, 'SOCKET', Path(work) / 'missing.sock'), patch.dict(os.environ, {'SAAS_LOGIN_TRANSPORT': 'auto'}):
            expected = Mock()
            with patch('xianyu_login._new_requests_session', return_value=expected) as factory:
                self.assertIs(adapter.create_login_session(), expected)
                factory.assert_called_once_with()

    def test_explicit_browser_does_not_fall_back_or_start_other_processes(self):
        with tempfile.TemporaryDirectory() as work, patch.object(adapter, 'SOCKET', Path(work) / 'missing.sock'), patch.dict(os.environ, {'SAAS_LOGIN_TRANSPORT': 'browser'}):
            with patch('xianyu_login._new_requests_session') as fallback, self.assertRaises(RuntimeError):
                adapter.create_login_session()
            fallback.assert_not_called()

    def test_http_mode_does_not_contact_a_configured_browser(self):
        with patch.dict(os.environ, {'SAAS_LOGIN_TRANSPORT': 'http'}), patch.object(adapter, 'BrowserLoginSession') as browser, patch('xianyu_login._new_requests_session') as factory:
            self.assertIs(adapter.create_login_session(), factory.return_value)
            browser.assert_not_called()

    def test_regular_file_cannot_impersonate_private_browser_socket(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / 'socket'
            path.write_text('not a service', encoding='utf-8')
            with patch.object(adapter, 'SOCKET', path), patch.dict(os.environ, {'SAAS_LOGIN_TRANSPORT': 'auto'}), self.assertRaises(RuntimeError):
                adapter.create_login_session()

    @unittest.skipUnless(os.name == 'posix', 'native Unix sockets are verified on Linux')
    def test_private_socket_uses_browser_and_busy_browser_is_not_bypassed(self):
        with tempfile.TemporaryDirectory() as work, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as service:
            path = Path(work) / 'browser.sock'
            service.bind(str(path))
            os.chmod(path, 0o600)
            with patch.object(adapter, 'SOCKET', path), patch.dict(os.environ, {'SAAS_LOGIN_TRANSPORT': 'auto'}):
                with patch.object(adapter, 'BrowserLoginSession') as browser:
                    self.assertIs(adapter.create_login_session(), browser.return_value)
                with patch.object(adapter, 'BrowserLoginSession', side_effect=RuntimeError('browser_login_busy')), patch('xianyu_login._new_requests_session') as fallback, self.assertRaises(RuntimeError):
                    adapter.create_login_session()
                fallback.assert_not_called()
                os.chmod(path, 0o666)
                with self.assertRaises(RuntimeError): adapter.create_login_session()


if __name__ == '__main__':
    unittest.main(verbosity=2)
