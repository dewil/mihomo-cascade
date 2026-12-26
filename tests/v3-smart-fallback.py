#!/usr/bin/env python3
"""FR-SMARTFB: smart-node fallback for v3 clients without a cascade block.

Spec: docs/2026-12-03-spec-user-flags.md (block "Режим smart-fallback").
Tests are tagged FR-SMARTFB-NN in the method name (test_FR_SMARTFB_NN_*) and in
the docstring, so `python3 tests/v3-smart-fallback.py -k FR_SMARTFB_04` finds them.

The "before" reference for byte-equality (FR-SMARTFB-04, 06) is the builder at
commit 98578b9 (the base of this feature), read with `git show`.

Requires PyYAML (to inspect config.yaml). No network, no root.
Run: python3 tests/v3-smart-fallback.py
"""
import base64
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from urllib.parse import quote

import yaml

ROOT = Path(__file__).resolve().parents[1]
BUILDER = ROOT / 'usr/local/sbin/mihomo-build-config'
BASE_COMMIT = '98578b9'
UDP_RULE = ('AND,((NETWORK,UDP),(NOT,((DST-PORT,443))),(NOT,((DST-PORT,53))),'
            '(NOT,((DST-PORT,123))),(NOT,((GEOIP,LAN))),(NOT,((GEOIP,RU)))),svc-de147')

CASCADE_HOSTS = {'de21': 'de21.example', 'de147': 'de147.example'}
NO_NODE_LOG = 'has no available node'
# (N) = number of services moved to smart nodes (coordinator answer, 04.12).
SMART_LOG_RE = re.compile(r'cascade v3: no cascade nodes in subscription, '
                          r'services routed via smart nodes \((\d+)\)')


def vless(host, name):
    return (f'vless://00000000-0000-4000-8000-000000000001@{host}:443'
            f'?security=tls&type=tcp#{quote(name)}')


def published():
    return ('cascade-contract: 3\n'
            'cascade-generation: 7\n'
            'cascade-nodes: {"n1-de21": {"server": "de21.example"}, '
            '"n2-de147": {"server": "de147.example"}}\n'
            'cascade-services: {"svc-de21": ["n1-de21"], "svc-de147": ["n2-de147"]}\n'
            'cascade-probes: ["n1-de21"]\n'
            'rules:\n'
            '  - "DOMAIN-SUFFIX,a.example,svc-de21"\n'
            '  - "DOMAIN-SUFFIX,b.example,svc-de147"\n'
            '  - "MATCH,DIRECT"\n')


def ref_builder_path():
    p = Path(tempfile.gettempdir()) / f'mihomo-build-config.{BASE_COMMIT}.{os.getuid()}'
    if not p.exists():
        out = subprocess.run(['git', '-C', str(ROOT), 'show',
                              f'{BASE_COMMIT}:usr/local/sbin/mihomo-build-config'],
                             capture_output=True, check=True).stdout
        p.write_bytes(out)
    return p


class Base(unittest.TestCase):
    def run_builder(self, builder, subscription, local=(), rules=None):
        """subscription: list of (host, name). Returns (result, base_dir)."""
        tmp = tempfile.TemporaryDirectory(prefix='v3-smart-')
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name) / 'base'
        base.mkdir()
        for n in ('config.base.yaml', 'iso3166_alpha2.txt'):
            shutil.copyfile(ROOT / 'etc/mihomo' / n, base / n)
        sub = Path(tmp.name) / 'sub.txt'
        sub.write_bytes(base64.b64encode(
            ('\n'.join(vless(h, n) for h, n in subscription) + '\n').encode()))
        (base / 'subscription.url').write_text(f'file://{sub}\n')
        (base / 'cascade-contract').write_text('3\n')
        (base / 'routing-rules.yaml').write_text(rules or published())
        (base / 'local-rules.yaml').write_text(
            'rules:\n' + ''.join(f'  - "{r}"\n' for r in local))
        env = dict(os.environ, MIHOMO_BASE=str(base), MIHOMO_MIN_NODES_ABS='1',
                   MIHOMO_MIN_NODES_RATIO='0.1')
        r = subprocess.run([sys.executable, str(builder)], env=env, cwd=str(base.parent),
                           capture_output=True, text=True, timeout=60)
        return r, base

    def build(self, subscription, local=(), rules=None):
        r, base = self.run_builder(BUILDER, subscription, local, rules)
        self.assertEqual(r.returncode, 0, r.stderr)
        text = (base / 'config.yaml').read_text()
        return r, base, text, yaml.safe_load(text)

    def reference(self, subscription, local=(), rules=None):
        r, base = self.run_builder(ref_builder_path(), subscription, local, rules)
        self.assertEqual(r.returncode, 0, r.stderr)
        text = (base / 'config.yaml').read_text()
        return r, text, yaml.safe_load(text)

    @staticmethod
    def groups(cfg):
        return {g['name']: g for g in cfg['proxy-groups']}

    @staticmethod
    def svc_groups(cfg):
        return {n: g for n, g in Base.groups(cfg).items() if n.startswith('svc-')}

    @staticmethod
    def members(cfg, group):
        """Group members: `proxies`, or what the provider hands out by `filter`.

        With `use` the names come from the provider payload, one expression per
        node (backtick-separated), in the order of the expressions.
        """
        if 'use' not in group:
            return group['proxies']
        payload = [p['name'] for name in group['use']
                   for p in cfg['proxy-providers'][name]['payload']]
        out = []
        for expr in group['filter'].split('`'):
            rx = re.compile(expr)
            out += [n for n in payload if rx.search(n) and n not in out]
        return out

    @staticmethod
    def node_groups(cfg):
        return {n: g for n, g in Base.groups(cfg).items() if n.startswith('node-')}

    def assert_all_rejected(self, cfg):
        svc = self.svc_groups(cfg)
        self.assertEqual({'svc-de21', 'svc-de147'}, set(svc))
        for n, g in svc.items():
            self.assertEqual('select', g['type'], n)
            self.assertEqual(['REJECT'], self.members(cfg, g), n)


SMART_SUB = [('ru.example', 'RU smart node'),
             ('ru16.example', 'RU16 smart node'),
             ('ru59.example', 'RU59 smart node'),
             ('plain1.example', 'RU2 plain node'),
             ('plain2.example', 'PL pl node')]
SMART_NAMES = ['RU smart node', 'RU16 smart node', 'RU59 smart node']
# Subscription order deliberately differs from name order, with plain rows between.
ORDERED_SUB = [('z.example', 'ZZ smart node'),
               ('p.example', 'PL plain node'),
               ('m.example', 'MM smart node'),
               ('q.example', 'QQ plain node'),
               ('a.example', 'AA smart node')]
ORDERED_SMART = ['ZZ smart node', 'MM smart node', 'AA smart node']


class SmartFallback(Base):
    def test_FR_SMARTFB_01_services_fall_back_to_smart_proxies(self):
        """FR-SMARTFB-01 (S-1): no cascade nodes + smart rows -> svc-* = fallback by smart."""
        r, _, _, cfg = self.build(SMART_SUB)
        svc = self.svc_groups(cfg)
        self.assertEqual({'svc-de21', 'svc-de147'}, set(svc))
        in_config_order = [p['name'] for p in cfg['proxies'] if p['name'] in SMART_NAMES]
        for n, g in svc.items():
            self.assertEqual('fallback', g['type'], n)
            self.assertEqual(SMART_NAMES, self.members(cfg, g), n)
            self.assertEqual(in_config_order, self.members(cfg, g), n)
            self.assertNotIn('REJECT', self.members(cfg, g), n)
            self.assertIn('gstatic', g['url'], n)
            self.assertEqual(30, g['interval'], n)
            self.assertEqual(5000, g['timeout'], n)
            self.assertIs(False, g['lazy'], n)
        self.assertNotIn(NO_NODE_LOG, r.stderr)

    def test_FR_SMARTFB_01_log_line_once(self):
        """FR-SMARTFB-01: one summary log line per build instead of per-service lines."""
        r, _, _, _ = self.build(SMART_SUB)
        found = SMART_LOG_RE.findall(r.stderr)
        self.assertEqual(['2'], found, r.stderr)  # (N) = 2 services (svc-de21, svc-de147)
        self.assertNotIn(NO_NODE_LOG, r.stderr)

    def test_FR_SMARTFB_01_order_is_subscription_order_not_sorted(self):
        """FR-SMARTFB-01: fallback proxies follow subscription order (profile position matters)."""
        _, _, _, cfg = self.build(ORDERED_SUB)
        self.assertNotEqual(sorted(ORDERED_SMART), ORDERED_SMART)
        svc = self.svc_groups(cfg)
        self.assertEqual({'svc-de21', 'svc-de147'}, set(svc))
        # NB: the builder sorts config['proxies'] by name (proxies.sort), so the
        # expected order is the SUBSCRIPTION order, taken before that sort.
        for n, g in svc.items():
            self.assertEqual('fallback', g['type'], n)
            self.assertEqual(ORDERED_SMART, self.members(cfg, g), n)
    def test_FR_SMARTFB_01_s6_udp_rule_targets_smart_fallback(self):
        """FR-SMARTFB-01 (S-6): foreign-UDP local rule on svc-de147 hits the smart fallback."""
        _, _, _, cfg = self.build(SMART_SUB, local=[UDP_RULE])
        rule = [x for x in cfg['rules'] if x.endswith(',svc-de147') and 'NETWORK,UDP' in x]
        self.assertEqual(1, len(rule), cfg['rules'])
        g = self.groups(cfg)['svc-de147']
        self.assertEqual('fallback', g['type'])
        self.assertEqual(SMART_NAMES, self.members(cfg, g))

    def test_FR_SMARTFB_02_marker_case_insensitive_suffix_and_flag(self):
        """FR-SMARTFB-02: case-insensitive, traffic suffix, flag before the name."""
        sub = [('a.example', 'RU A SMART NODE'),
               ('b.example', 'RU B Smart Node - 12.3GB'),
               ('c.example', '\U0001F1F7\U0001F1FA ru c smart node'),
               ('d.example', 'RU2 node')]
        _, _, _, cfg = self.build(sub)
        expected = [p['name'] for p in cfg['proxies'] if p['name'] != 'RU2 node']
        self.assertEqual(3, len(expected))
        for n, g in self.svc_groups(cfg).items():
            self.assertEqual('fallback', g['type'], n)
            self.assertEqual(expected, self.members(cfg, g), n)
            self.assertNotIn('RU2 node', self.members(cfg, g), n)

    def test_FR_SMARTFB_02_non_smart_names_do_not_count(self):
        """FR-SMARTFB-02: names matching only loosely are not smart -> REJECT as before."""
        sub = [('a.example', 'RU2 node'), ('b.example', 'RU smartnode'),
               ('c.example', 'RU smart nodes'), ('d.example', 'RU smart-node'),
               ('e.example', 'RU xsmart node')]
        r, _, _, cfg = self.build(sub)
        self.assert_all_rejected(cfg)
        self.assertNotIn('routed via smart nodes', r.stderr)

    def test_FR_SMARTFB_03_no_cascade_no_smart_keeps_reject(self):
        """FR-SMARTFB-03 (S-2): plain rows only -> select/REJECT, per-service log, rc 0, == before."""
        sub = [('a.example', 'RU a node'), ('b.example', 'PL b node')]
        r, _, text, cfg = self.build(sub)
        self.assert_all_rejected(cfg)
        for svc in ('svc-de21', 'svc-de147'):
            self.assertIn(f'cascade v3: service {svc} has no available node, REJECT',
                          r.stderr)
        self.assertNotIn('routed via smart nodes', r.stderr)
        _, ref_text, _ = self.reference(sub)
        self.assertEqual(ref_text, text)

    def test_FR_SMARTFB_04_cascade_present_output_unchanged(self):
        """FR-SMARTFB-04 (S-3): cascade rows present -> bytes equal to the base builder."""
        cascade = [(CASCADE_HOSTS['de21'], 'DE de21 node'),
                   (CASCADE_HOSTS['de147'], 'DE de147 node')]
        for label, sub in (('cascade only', cascade),
                           ('cascade + smart', cascade + SMART_SUB),
                           ('cascade + plain', cascade + SMART_SUB[3:])):
            with self.subTest(label):
                r, _, text, cfg = self.build(sub)
                ref_r, ref_text, _ = self.reference(sub)
                self.assertEqual(ref_text, text)
                self.assertEqual(ref_r.stderr, r.stderr)
                self.assertNotIn('routed via smart nodes', r.stderr)
                for g in self.svc_groups(cfg).values():
                    for smart in SMART_NAMES:
                        self.assertNotIn(smart, self.members(cfg, g))

    def test_FR_SMARTFB_05_partial_cascade_no_smart_mixed_in(self):
        """FR-SMARTFB-05 (S-4): one service has its node, the other has none -> REJECT, no smart."""
        sub = [(CASCADE_HOSTS['de21'], 'DE de21 node')] + SMART_SUB
        r, _, text, cfg = self.build(sub)
        svc = self.svc_groups(cfg)
        self.assertEqual(['REJECT'], svc['svc-de147']['proxies'])
        self.assertEqual('select', svc['svc-de147']['type'])
        self.assertIn('DE de21 node', svc['svc-de21']['proxies'])
        for g in svc.values():
            for smart in SMART_NAMES:
                self.assertNotIn(smart, self.members(cfg, g))
        self.assertIn('service svc-de147 has no available node', r.stderr)
        self.assertNotIn('routed via smart nodes', r.stderr)
        _, ref_text, _ = self.reference(sub)
        self.assertEqual(ref_text, text)

    def test_FR_SMARTFB_06_probe_groups_unchanged(self):
        """FR-SMARTFB-06 (S-7): node-* groups equal to the base builder; empty members -> REJECT."""
        cascade = [(CASCADE_HOSTS['de21'], 'DE de21 node')]
        for label, sub in (('smart mode', SMART_SUB),
                           ('plain only', SMART_SUB[3:]),
                           ('cascade + smart', cascade + SMART_SUB)):
            with self.subTest(label):
                _, _, _, cfg = self.build(sub)
                _, _, ref_cfg = self.reference(sub)
                self.assertEqual(self.node_groups(ref_cfg), self.node_groups(cfg))
                self.assertTrue(self.node_groups(cfg))
        _, _, _, cfg = self.build(SMART_SUB)
        self.assertEqual({'name': 'node-n1-de21', 'type': 'select', 'proxies': ['REJECT']},
                         self.node_groups(cfg)['node-n1-de21'])

    def test_FR_SMARTFB_07_no_foreign_servers_or_names(self):
        """FR-SMARTFB-07: only subscription servers/names appear; no exit address leaks."""
        r, _, text, cfg = self.build(SMART_SUB)
        sub_hosts = {h for h, _ in SMART_SUB}
        sub_names = {n for _, n in SMART_SUB}
        self.assertEqual(sub_hosts, {p['server'] for p in cfg['proxies']})
        for g in self.svc_groups(cfg).values():
            self.assertTrue(set(self.members(cfg, g)) <= sub_names, self.members(cfg, g))
        for host in CASCADE_HOSTS.values():
            self.assertNotIn(host, text)
            self.assertNotIn(host, r.stderr)

    def test_FR_SMARTFB_08_policy_name_collision_still_skipped(self):
        """FR-SMARTFB-08: proxies named like policies are skipped and never reach the fallback."""
        sub = SMART_SUB + [('x.example', 'svc-de21'), ('y.example', 'GLOBAL'),
                           ('z.example', 'REJECT')]
        r, _, _, cfg = self.build(sub)
        self.assertIn('proxy name collides with policy, skipped', r.stderr)
        names = {p['name'] for p in cfg['proxies']}
        self.assertFalse(names & {'svc-de21', 'GLOBAL', 'REJECT'})
        for n, g in self.svc_groups(cfg).items():
            self.assertEqual('fallback', g['type'], n)
            self.assertEqual(SMART_NAMES, self.members(cfg, g), n)

    def test_FR_SMARTFB_04_dropped_cascade_row_still_counts_as_cascade_present(self):
        """FR-SMARTFB-04: a cascade-matching row dropped for a reserved name still means
        "cascade present" -> bytes equal to the base builder (no smart fallback)."""
        sub = [(CASCADE_HOSTS['de21'], 'svc-de21'), ('ru.example', 'RU smart node')]
        r, _, text, cfg = self.build(sub)
        ref_r, ref_text, _ = self.reference(sub)
        self.assertEqual(ref_text, text)
        self.assertEqual(ref_r.stderr, r.stderr)
        self.assertNotIn('routed via smart nodes', r.stderr)
        self.assert_all_rejected(cfg)

    def test_FR_SMARTFB_04_duplicate_name_cascade_row_still_counts_as_cascade_present(self):
        """FR-SMARTFB-04: a cascade row sharing a name with an earlier row (dropped by the
        name dedup) still means "cascade present" -> bytes equal to the base builder."""
        sub = [('ru.example', 'RU smart node'), (CASCADE_HOSTS['de21'], 'RU smart node')]
        r, _, text, cfg = self.build(sub)
        ref_r, ref_text, _ = self.reference(sub)
        self.assertEqual(ref_text, text)
        self.assertEqual(ref_r.stderr, r.stderr)
        self.assertNotIn('routed via smart nodes', r.stderr)
        self.assert_all_rejected(cfg)

    def test_FR_SMARTFB_09_valid_yaml_references_and_deterministic(self):
        """FR-SMARTFB-09: valid YAML, every group member resolves, rebuild is a no-op."""
        _, base, text, cfg = self.build(SMART_SUB, local=[UDP_RULE])
        known = {p['name'] for p in cfg['proxies']} | set(self.groups(cfg)) | {
            'DIRECT', 'REJECT'}
        for g in cfg['proxy-groups']:
            self.assertTrue(set(self.members(cfg, g)) <= known, g['name'])
        for rule in cfg['rules']:
            target = rule.rsplit(',', 1)[-1]
            if target.startswith(('svc-', 'node-')):
                self.assertIn(target, known)
        cfgfile = base / 'config.yaml'
        before = cfgfile.stat().st_mtime_ns
        env = dict(os.environ, MIHOMO_BASE=str(base), MIHOMO_MIN_NODES_ABS='1',
                   MIHOMO_MIN_NODES_RATIO='0.1')
        r = subprocess.run([sys.executable, str(BUILDER)], env=env, cwd=str(base.parent),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(0, r.returncode, r.stderr)
        self.assertEqual(text, cfgfile.read_text())
        self.assertEqual(before, cfgfile.stat().st_mtime_ns, 'config rewritten without change')

    def test_FR_SMARTFB_09_mihomo_t_validates_config(self):
        """FR-SMARTFB-09: `mihomo -t` is mandatory when the binary is in PATH.

        Without the binary the check is skipped explicitly (visible as SKIP);
        the other FR-09 checks stay mandatory.
        """
        mihomo = shutil.which('mihomo')
        if not mihomo:
            self.skipTest('mihomo binary not in PATH: `mihomo -t` check NOT performed')
        _, base, _, _ = self.build(SMART_SUB, local=[UDP_RULE])
        t = subprocess.run([mihomo, '-t', '-d', str(base), '-f', str(base / 'config.yaml')],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(0, t.returncode, t.stdout + t.stderr)


class RotGuard(unittest.TestCase):
    def test_every_criterion_has_a_tagged_test(self):
        names = [n for n in dir(SmartFallback) if n.startswith('test_')]
        for i in range(1, 10):
            tag = f'test_FR_SMARTFB_{i:02d}_'
            self.assertTrue(any(n.startswith(tag) for n in names), tag)


if __name__ == '__main__':
    unittest.main(verbosity=2)
