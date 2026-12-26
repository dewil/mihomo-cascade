#!/usr/bin/env python3
"""FR-SR: same-country tunnel reserves for v3 smart fallback.

Spec: docs/dev/2026-12-26-spec-smart-reserve.md.
The before reference is commit 35533f2, read with git show.
Requires PyYAML. Uses file subscriptions, no network and no root.
Run: nice -n 19 python3 tests/v3-smart-reserve.py
"""
import base64
import copy
import json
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
BASE_COMMIT = '35533f2'
SERVICES = ('svc-de21', 'svc-se5', 'svc-mail')
SMART = ['RU-1 smart node', 'RU-2 smart node']
RESERVE_NAMES = ['RU-1 smart node', 'RU-3 tunnel DE', 'RU-2 smart node',
                 'RU-4 tunnel DE', 'RU-5 tunnel SE']
EXPECTED = {'svc-de21': SMART + ['RU-3 tunnel DE', 'RU-4 tunnel DE'],
            'svc-se5': SMART + ['RU-5 tunnel SE'], 'svc-mail': SMART}


def subscription(names):
    return [(f'192.0.2.{i}', name) for i, name in enumerate(names, 1)]


def published(services=SERVICES):
    return contract_yaml({
        'cascade-contract': 3, 'cascade-generation': 7,
        'cascade-nodes': {'n1-de21': {'server': '198.51.100.21'},
                          'n2-se5': {'server': '198.51.100.5'}},
        'cascade-services': {s: ['n1-de21'] for s in services},
        'cascade-probes': ['n1-de21'],
        'rules': [f'IP-CIDR,203.0.113.{i}/32,{s}'
                  for i, s in enumerate(services, 1)] + ['MATCH,DIRECT'],
    })


def contract_yaml(data):
    # Contract collections use inline JSON, as in v3-smart-fallback.py.
    collections = ('cascade-nodes', 'cascade-services', 'cascade-probes')
    return ''.join(f'{key}: {json.dumps(value)}\n' if key in collections
                   else yaml.safe_dump({key: value}, sort_keys=False)
                   for key, value in data.items())


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reference_tmp = tempfile.TemporaryDirectory(prefix='v3-reserve-ref-')
        cls.addClassCleanup(cls.reference_tmp.cleanup)
        cls.reference_builder = Path(cls.reference_tmp.name) / 'builder'
        r = subprocess.run(['git', '-C', str(ROOT), 'show',
                            f'{BASE_COMMIT}:usr/local/sbin/mihomo-build-config'],
                           capture_output=True, check=True, timeout=30)
        cls.reference_builder.write_bytes(r.stdout)

    def prepare(self, sub, services=SERVICES, local=(), rules=None):
        tmp = tempfile.TemporaryDirectory(prefix='v3-reserve-')
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name) / 'base'
        base.mkdir()
        for name in ('config.base.yaml', 'iso3166_alpha2.txt'):
            shutil.copyfile(ROOT / 'etc/mihomo' / name, base / name)
        (base / 'subscription.url').write_text(
            f'file://{base.parent / "sub.txt"}\n')
        (base / 'cascade-contract').write_text('3\n')
        (base / 'routing-rules.yaml').write_text(rules or published(services))
        (base / 'local-rules.yaml').write_text(yaml.safe_dump({'rules': list(local)}))
        self.write_subscription(base, sub)
        return base

    @staticmethod
    def write_subscription(base, sub):
        rows = [f'vless://00000000-0000-4000-8000-000000000001@{host}:443'
                f'?security=tls&type=tcp#{quote(name)}' for host, name in sub]
        (base.parent / 'sub.txt').write_bytes(
            base64.b64encode(('\n'.join(rows) + '\n').encode()))

    @staticmethod
    def run_builder(builder, base, **settings):
        env = dict(os.environ)
        for name in tuple(env):
            if name.startswith('MIHOMO_'):
                del env[name]
        env.update(MIHOMO_BASE=str(base), MIHOMO_MIN_NODES_ABS='1',
                   MIHOMO_MIN_NODES_RATIO='0.1')
        env.update(settings)
        return subprocess.run([sys.executable, str(builder)], env=env,
                              cwd=str(base.parent), capture_output=True,
                              text=True, timeout=60)

    def build(self, sub=None, builder=BUILDER, **kwargs):
        base = self.prepare(subscription(RESERVE_NAMES) if sub is None else sub, **kwargs)
        r = self.run_builder(builder, base)
        self.assertEqual(0, r.returncode, r.stderr)
        return r, base, yaml.safe_load((base / 'config.yaml').read_bytes())

    @staticmethod
    def groups(cfg):
        return {g['name']: g for g in cfg['proxy-groups']}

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

    def listed_view(self, cfg):
        """Config with provider groups rewritten to plain `proxies` lists."""
        view = copy.deepcopy(cfg)
        for group in view['proxy-groups']:
            if 'use' in group:
                group['proxies'] = self.members(cfg, group)
                del group['use'], group['filter']
        view.pop('proxy-providers', None)
        return view

    def assert_unchanged(self, sub, smart=False, **kwargs):
        current = self.prepare(sub, **kwargs)
        reference = self.prepare(sub, **kwargs)
        result = self.run_builder(BUILDER, current)
        before = self.run_builder(self.reference_builder, reference)
        self.assertEqual(before.returncode, result.returncode, result.stderr)
        self.assertEqual(0, before.returncode, before.stderr)
        self.assertEqual((reference / 'build-state.json').read_bytes(),
                         (current / 'build-state.json').read_bytes())
        if smart:
            # Smart mode moves members into a provider (single-probe spec); the
            # reference lists them in `proxies`. Compare the same content.
            self.assertEqual(
                yaml.safe_load((reference / 'config.yaml').read_bytes()),
                self.listed_view(yaml.safe_load((current / 'config.yaml').read_bytes())))
        else:
            self.assertEqual((reference / 'config.yaml').read_bytes(),
                             (current / 'config.yaml').read_bytes(), 'config.yaml')
        return yaml.safe_load((current / 'config.yaml').read_bytes())


class SmartReserve(Base):
    def test_FR_SR_01_service_members(self):
        """FR-SR-01: smart rows first, reserves only for the service country."""
        _, _, cfg = self.build()
        groups = self.groups(cfg)
        self.assertEqual(set(SERVICES), {n for n in groups if n.startswith('svc-')})
        for name in SERVICES:
            with self.subTest(service=name):
                self.assertEqual(EXPECTED[name], self.members(cfg, groups[name]))

    def test_FR_SR_01_fallback_parameters_unchanged(self):
        """FR-SR-01: fallback type and health-check settings stay unchanged."""
        _, _, cfg = self.build()
        for name in SERVICES:
            with self.subTest(service=name):
                g = self.groups(cfg)[name]
                self.assertEqual('fallback', g['type'])
                self.assertEqual('https://www.gstatic.com/generate_204', g['url'])
                self.assertEqual(30, g['interval'])
                self.assertEqual(5000, g['timeout'])
                self.assertIs(False, g['lazy'])

    def test_FR_SR_02_subscription_order(self):
        """FR-SR-02: reserve order follows the subscription, not sorted names."""
        _, _, cfg = self.build(subscription(
            ['RU-4 tunnel DE', 'RU-3 tunnel DE', 'RU-1 smart node']))
        self.assertEqual(['RU-1 smart node', 'RU-4 tunnel DE', 'RU-3 tunnel DE'],
                         self.members(cfg, self.groups(cfg)['svc-de21']))

    def test_FR_SR_03_recognized_tunnels(self):
        """FR-SR-03: case, traffic suffix and matching leading flag are accepted."""
        tunnels = ['RU-3 Tunnel de - 12.3GB', 'TUNNEL DE', '🇩🇪 RU-6 tunnel DE']
        for name in tunnels:
            with self.subTest(name=name):
                _, _, cfg = self.build(subscription(['RU-1 smart node', name]))
                self.assertEqual(['RU-1 smart node', name],
                                 self.members(cfg, self.groups(cfg)['svc-de21']))

    def test_FR_SR_03_rejected_tunnel_names(self):
        """FR-SR-03: loose matches, other exits and mismatched flags are excluded."""
        names = ['RU-3 tunnels DE', 'RU-3 xtunnel DE', 'DE tunnel',
                 'DE-3 tunnel SE', 'RU-3 tunnel DEX', 'RU-3 tunnel DE5',
                 '🇸🇪 RU-3 tunnel DE', 'DE plain node']
        _, _, cfg = self.build(subscription(['RU-1 smart node'] + names))
        groups = self.groups(cfg)
        self.assertEqual(['RU-1 smart node'], self.members(cfg, groups['svc-de21']))
        self.assertEqual(['RU-1 smart node'], self.members(cfg, groups['svc-mail']))
        for service in SERVICES:
            self.assertNotIn('🇸🇪 RU-3 tunnel DE', self.members(cfg, groups[service]))

    def test_FR_SR_03_dual_marker_once_among_smart_nodes(self):
        """FR-SR-03: a row with both markers remains smart, with no second copy."""
        names = ['RU-1 smart node', 'RU-3 tunnel DE smart node', 'RU-2 smart node']
        _, _, cfg = self.build(subscription(names))
        for service in SERVICES:
            self.assertEqual(names, self.members(cfg, self.groups(cfg)[service]))

    def test_FR_SR_03_duplicate_tunnel_name(self):
        """FR-SR-03: duplicate subscription names contribute a single reserve."""
        _, _, cfg = self.build(subscription(
            ['RU-1 smart node', 'RU-3 tunnel DE', 'RU-3 tunnel DE']))
        self.assertEqual(['RU-1 smart node', 'RU-3 tunnel DE'],
                         self.members(cfg, self.groups(cfg)['svc-de21']))

    def test_FR_SR_03_service_country_boundaries(self):
        """FR-SR-03: digit, hyphen or end delimit a country; no ISO lookup."""
        services = ('svc-de21', 'svc-de-chat', 'svc-de', 'svc-mail',
                    'svc-dex', 'svc-zz1')
        names = ['RU-1 smart node', 'RU-3 tunnel DE', 'RU-4 tunnel ZZ']
        _, _, cfg = self.build(subscription(names), services=services)
        groups = self.groups(cfg)
        for service in services:
            with self.subTest(service=service):
                expected = names[:1]
                if service in ('svc-de21', 'svc-de-chat', 'svc-de'):
                    expected += [names[1]]
                elif service == 'svc-zz1':
                    expected += [names[2]]
                self.assertEqual(expected, self.members(cfg, groups[service]))

    def test_FR_SR_04_a_smart_without_tunnels(self):
        """FR-SR-04(a): smart-only output is byte-identical to the reference."""
        self.assert_unchanged(subscription(SMART), smart=True)

    def test_FR_SR_04_b_tunnels_without_matching_services(self):
        """FR-SR-04(b): unrelated country reserves do not change output."""
        self.assert_unchanged(subscription(SMART + ['RU-3 tunnel PL']), smart=True)

    def test_FR_SR_04_c_cascade_present(self):
        """FR-SR-04(c): cascade mode stays byte-identical."""
        self.assert_unchanged([('198.51.100.21', 'DE cascade node')] +
                              subscription(SMART + ['RU-3 tunnel DE']))

    def test_FR_SR_04_d_no_smart_remains_reject(self):
        """FR-SR-04(d): tunnel-only subscriptions keep select/REJECT."""
        cfg = self.assert_unchanged(subscription(['RU-3 tunnel DE']))
        for service in SERVICES:
            g = self.groups(cfg)[service]
            self.assertEqual('select', g['type'])
            self.assertEqual(['REJECT'], g['proxies'])

    def test_FR_SR_04_e_services_without_country(self):
        """FR-SR-04(e): service names without country keep the old output."""
        self.assert_unchanged(subscription(SMART + ['RU-3 tunnel MA']), smart=True,
                              services=('svc-mail', 'svc-x'))

    def test_FR_SR_04_f_smart_fallback_inputs(self):
        """FR-SR-04(f): neighboring fixtures, with documentation IP addresses.

        Names, row order, collisions, cascade matches and local-rule targets
        mirror v3-smart-fallback.py; host and domain fixtures use test IPs.
        """
        smart = subscription(['RU smart node', 'RU16 smart node', 'RU59 smart node',
                              'RU2 plain node', 'PL pl node'])
        cascade = [('198.51.100.21', 'DE de21 node'),
                   ('198.51.100.147', 'DE de147 node')]
        rules = yaml.safe_load(published(('svc-de21', 'svc-de147')))
        rules['cascade-nodes'] = {
            'n1-de21': {'server': cascade[0][0]},
            'n2-de147': {'server': cascade[1][0]}}
        rules['cascade-services']['svc-de147'] = ['n2-de147']
        rules = contract_yaml(rules)
        udp_rule = ('AND,((NETWORK,UDP),(NOT,((DST-PORT,443))),(NOT,((DST-PORT,53))),'
                    '(NOT,((DST-PORT,123))),(NOT,((GEOIP,LAN))),(NOT,((GEOIP,RU)))),'
                    'svc-de147')
        # The flag marks smart mode: members move into a provider there.
        cases = [
            ('smart', smart, (), True),
            ('ordered', subscription(['ZZ smart node', 'PL plain node', 'MM smart node',
                                      'QQ plain node', 'AA smart node']), (), True),
            ('local UDP', smart, (udp_rule,), True),
            ('smart markers', subscription(['RU A SMART NODE', 'RU B Smart Node - 12.3GB',
                                            '🇷🇺 ru c smart node', 'RU2 node']), (), True),
            ('non-smart markers', subscription(['RU2 node', 'RU smartnode', 'RU smart nodes',
                                                'RU smart-node', 'RU xsmart node']), (), False),
            ('plain', subscription(['RU a node', 'PL b node']), (), False),
            ('cascade', cascade, (), False),
            ('cascade and smart', cascade + smart, (), False),
            ('cascade and plain', cascade + smart[3:], (), False),
            ('partial cascade', cascade[:1] + smart, (), False),
            ('plain subset', smart[3:], (), False),
            ('reserved names', smart + subscription(['svc-de21', 'GLOBAL', 'REJECT']), (),
             True),
            ('dropped cascade', [(cascade[0][0], 'svc-de21')] + smart[:1], (), False),
            ('duplicate cascade', smart[:1] + [(cascade[0][0], 'RU smart node')], (), False),
        ]
        for label, sub, local, is_smart in cases:
            with self.subTest(case=label):
                self.assert_unchanged(sub, smart=is_smart, rules=rules, local=local)

    def test_FR_SR_05_only_service_member_lists_change(self):
        """FR-SR-05: all other config data and state remain identical."""
        _, base, cfg = self.build()
        _, ref_base, ref = self.build(builder=self.reference_builder)
        current = self.listed_view(cfg)
        groups = self.groups(current)
        before = self.groups(ref)
        for service in SERVICES:
            old = before[service]['proxies']
            self.assertEqual(old, groups[service]['proxies'][:len(old)], service)
            groups[service]['proxies'] = old
        self.assertEqual(ref, current)
        self.assertEqual((ref_base / 'build-state.json').read_bytes(),
                         (base / 'build-state.json').read_bytes())

    def test_FR_SR_06_rebuild_byte_identical(self):
        """FR-SR-06: unchanged subscription produces identical config bytes."""
        _, base, _ = self.build()
        before = (base / 'config.yaml').read_bytes()
        r = self.run_builder(BUILDER, base)
        self.assertEqual(0, r.returncode, r.stderr)
        self.assertEqual(before, (base / 'config.yaml').read_bytes())

    def test_FR_SR_07_local_rules(self):
        """FR-SR-07: valid local rule leads, stale target is skipped as before."""
        local = ['IP-CIDR,203.0.113.201/32,svc-de21',
                 'IP-CIDR,203.0.113.202/32,svc-old']
        r, _, cfg = self.build(local=local)
        ref_r, _, ref = self.build(builder=self.reference_builder, local=local)
        self.assertEqual(local[0], cfg['rules'][0])
        self.assertEqual(ref['rules'], cfg['rules'])
        self.assertNotIn(local[1], cfg['rules'])
        skipped = lambda text: [line for line in text.splitlines()
                                if 'local rule skipped' in line]
        self.assertTrue(skipped(ref_r.stderr), ref_r.stderr)
        self.assertEqual(skipped(ref_r.stderr), skipped(r.stderr))
        self.assertEqual(EXPECTED['svc-de21'],
                         self.members(cfg, self.groups(cfg)['svc-de21']))

    def test_FR_SR_07_shrink_guard_and_override(self):
        """FR-SR-07: shrink returns 3 without override and succeeds with it."""
        large = subscription(RESERVE_NAMES + [f'RU-{i} plain node' for i in range(6, 21)])
        small = subscription(['RU-1 smart node', 'RU-3 tunnel DE'])
        outcomes = []
        for builder in (self.reference_builder, BUILDER):
            with self.subTest(builder=builder.name):
                base = self.prepare(large)
                settings = {'MIHOMO_MIN_NODES_ABS': '3', 'MIHOMO_MIN_NODES_RATIO': '0.5'}
                seed = self.run_builder(builder, base, **settings)
                self.assertEqual(0, seed.returncode, seed.stderr)
                self.write_subscription(base, small)
                blocked = self.run_builder(builder, base, **settings)
                self.assertEqual(3, blocked.returncode, blocked.stderr)
                allowed = self.run_builder(builder, base, MIHOMO_ALLOW_SHRINK='1', **settings)
                self.assertEqual(0, allowed.returncode, allowed.stderr)
                outcomes.append((blocked.returncode, allowed.returncode))
        self.assertEqual(2, len(outcomes))
        self.assertEqual(outcomes[0], outcomes[1])

    def test_FR_SR_08_mihomo_validates_config(self):
        """FR-SR-08: validate when mihomo is installed; explicitly skip otherwise."""
        mihomo = shutil.which('mihomo')
        if not mihomo:
            self.skipTest('mihomo binary not in PATH: mihomo -t NOT performed')
        _, base, _ = self.build()
        r = subprocess.run([mihomo, '-t', '-d', str(base), '-f', str(base / 'config.yaml')],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(0, r.returncode, r.stdout + r.stderr)

    def test_FR_SR_10_existing_smart_fallback_suite(self):
        """FR-SR-10 (partial): run the authorized neighboring suite unchanged.

        The full tests/ suite needs a separate run outside this file.
        """
        r = subprocess.run(['nice', '-n', '19', sys.executable,
                            str(ROOT / 'tests/v3-smart-fallback.py')],
                           capture_output=True, text=True, timeout=300)
        self.assertEqual(0, r.returncode, r.stdout + r.stderr)
        # Keep the neighboring suite's totals and explicit skips visible.
        sys.stderr.write(r.stderr)


if __name__ == '__main__':
    unittest.main(verbosity=2)
