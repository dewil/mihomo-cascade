#!/usr/bin/env python3
"""mihomo.service starts on the last config.yaml when the builder fails.

Run: python3 tests/start-last-config.py
No network, root or systemd needed: ExecStartPre lines of the unit are run in a
sandbox with systemd's "-" semantics and a fake builder.
"""
from importlib.machinery import SourceFileLoader
import importlib.util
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

    def test_start_timeout(self):
        self.assertRegex(UNIT, r'(?m)^TimeoutStartSec=300$')

    def test_interrupted_write_keeps_last_config(self):
        loader = SourceFileLoader('builder', str(BUILDER))
        module = importlib.util.module_from_spec(importlib.util.spec_from_loader('builder', loader))
        with mock.patch('sys.dont_write_bytecode', True):
            loader.exec_module(module)
        self.config.write_text('previous\n')
        # Interrupt after the temporary file is written, before the replace.
        with mock.patch.object(module.subprocess, 'run', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                module._write_if_changed(self.config, 'next\n')
        self.assertEqual(self.config.read_text(), 'previous\n')


if __name__ == '__main__':
    unittest.main(verbosity=2)
