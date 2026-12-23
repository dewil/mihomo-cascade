#!/usr/bin/env python3
"""mihomo.service starts on the last config.yaml when the builder fails.

Run: python3 tests/start-last-config.py
No network, root or systemd needed: ExecStartPre lines of the unit are run in a
sandbox with systemd's "-" semantics and a fake builder.
"""
import contextlib
from importlib.machinery import SourceFileLoader
import importlib.util
import io
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
UNIT = (ROOT / 'etc/systemd/system/mihomo.service').read_text()
BUILDER = ROOT / 'usr/local/sbin/mihomo-build-config'


class StartLastConfig(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='start-last-')
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.config = self.home / 'config.yaml'

    def starts(self, builder_code):
        builder = self.home / 'mihomo-build-config'
        builder.write_text(f'#!/bin/sh\nexit {builder_code}\n')
        builder.chmod(0o755)
        for line in re.findall(r'^ExecStartPre=(.*)$', UNIT, re.MULTILINE):
            prefix = re.match(r'[-+@:!]*', line)[0]
            command = shlex.split(line[len(prefix):])
            if command[0] == '/usr/bin/ln':
                continue
            command = [arg.replace('/usr/local/sbin/mihomo-build-config', str(builder))
                          .replace('/etc/mihomo/config.yaml', str(self.config))
                       for arg in command]
            if subprocess.run(command).returncode and '-' not in prefix:
                return False
        return True

    def test_failed_build_starts_on_last_config(self):
        self.config.write_text('previous\n')
        for code in (1, 3):
            with self.subTest(code=code):
                self.assertTrue(self.starts(code))
        self.assertEqual(self.config.read_text(), 'previous\n')

    def test_no_config_fails(self):
        for code in (0, 1, 3):
            with self.subTest(code=code):
                self.assertFalse(self.starts(code))

    def test_empty_config_fails(self):
        self.config.touch()
        self.assertFalse(self.starts(1))

    def update_step(self, builder_code):
        """Runs the final step of install.sh in update mode; returns (code, calls)."""
        text = (ROOT / 'install.sh').read_text()
        step = text[text.index('systemctl enable mihomo\n'):text.index('if [ "$MODE" = "fresh" ] && [ "$UPDATER_NEW_INSTALL"')]
        calls = self.home / 'calls'
        for name, code in (('systemctl', 0), ('mihomo-build-config', builder_code)):
            stub = self.home / name
            stub.write_text(f'#!/bin/sh\necho "{name} $*" >> {calls}\nexit {code}\n')
            stub.chmod(0o755)
        step = step.replace('/usr/local/sbin/mihomo-build-config', str(self.home / 'mihomo-build-config'))
        result = subprocess.run(['bash', '-c', 'set -euo pipefail\nMODE=update\n' + step],
                                env={'PATH': f'{self.home}:/usr/bin:/bin'}, capture_output=True)
        return result.returncode, calls.read_text()

    def test_manual_update_stops_when_builder_refuses(self):
        for code in (1, 3):
            with self.subTest(code=code):
                result, calls = self.update_step(code)
                self.assertNotEqual(result, 0)
                self.assertNotIn('restart', calls)

    def test_manual_update_restarts_after_build(self):
        result, calls = self.update_step(0)
        self.assertEqual(result, 0)
        self.assertLess(calls.index('mihomo-build-config'), calls.index('systemctl restart mihomo'))

    def test_refresh_rolls_back_by_rename(self):
        script = (ROOT / 'usr/local/sbin/mihomo-refresh').read_text()
        script = script.replace('/etc/mihomo', str(self.home)).replace('/run/', f'{self.home}/')
        script = script.replace('/usr/local/sbin/mihomo-build-config', str(self.home / 'mihomo-build-config'))
        stubs = {
            'mihomo-build-config': f'printf broken > {self.config}',
            'mihomo': 'exit 1',
            'logger': 'exit 0',
            # The script must not write into the live file directly.
            'cp': f'for last; do :; done; [ "$last" != {self.config} ] || exit 9; exec /usr/bin/cp "$@"',
        }
        for name, body in stubs.items():
            (self.home / name).write_text(f'#!/bin/bash\n{body}\n')
            (self.home / name).chmod(0o755)
        self.config.write_text('previous\n')
        result = subprocess.run(['bash', '-c', script], capture_output=True, text=True,
                                env={'PATH': f'{self.home}:/usr/bin:/bin', 'MIHOMO_BIN': str(self.home / 'mihomo')})
        self.assertEqual(result.returncode, 1)
        self.assertIn('откатился на предыдущий', result.stderr)
        self.assertEqual(self.config.read_text(), 'previous\n')

    def test_download_failure_does_not_print_url(self):
        module = self.load_builder()
        error = subprocess.CalledProcessError(6, ['curl', 'https://sub.example.invalid/SYNTHETIC_TOKEN'])
        stderr = io.StringIO()
        with mock.patch.object(module.subprocess, 'run', side_effect=error), contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit):
                module._download_subscription('https://sub.example.invalid/SYNTHETIC_TOKEN')
        self.assertIn('6', stderr.getvalue())
        self.assertNotIn('SYNTHETIC_TOKEN', stderr.getvalue())

    def load_builder(self):
        loader = SourceFileLoader('builder', str(BUILDER))
        module = importlib.util.module_from_spec(importlib.util.spec_from_loader('builder', loader))
        with mock.patch('sys.dont_write_bytecode', True):
            loader.exec_module(module)
        return module

    def test_start_timeout(self):
        self.assertRegex(UNIT, r'(?m)^TimeoutStartSec=300$')

    def test_interrupted_write_keeps_last_config(self):
        module = self.load_builder()
        self.config.write_text('previous\n')
        # Interrupt after the temporary file is written, before the replace.
        with mock.patch.object(module.subprocess, 'run', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                module._write_if_changed(self.config, 'next\n')
        self.assertEqual(self.config.read_text(), 'previous\n')


if __name__ == '__main__':
    unittest.main(verbosity=2)
