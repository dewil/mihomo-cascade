#!/usr/bin/env python3
"""FR-SP: one health probe per node in v3 smart-fallback mode.

Spec: docs/dev/2026-12-26-spec-single-probe.md.
The before reference is commit 643de25 (feat/smart-reserve), read with git show.
Requires PyYAML. Uses file subscriptions, no network and no root.
FR-SP-08 and FR-SP-09 need a real mihomo: MIHOMO_BIN=/path/to/mihomo or PATH.
Without the binary they are skipped explicitly.
Run: nice -n 19 python3 tests/v3-single-probe.py
"""
import base64
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
from urllib.parse import quote

import yaml

ROOT = Path(__file__).resolve().parents[1]
BUILDER = ROOT / 'usr/local/sbin/mihomo-build-config'
BASE_COMMIT = '643de25'
PROVIDER = 'cascade-smart'
PROBE_URL = 'https://www.gstatic.com/generate_204'
SERVICES = ('svc-de21', 'svc-se5', 'svc-mail')
SERVICES4 = ('svc-de21', 'svc-se5', 'svc-mail', 'svc-chat')
SMART = ['RU-1 smart node', 'RU-2 smart node']
# Same inputs and expectations as FR-SR-01 in v3-smart-reserve.py.
RESERVE_NAMES = ['RU-1 smart node', 'RU-3 tunnel DE', 'RU-2 smart node',
                 'RU-4 tunnel DE', 'RU-5 tunnel SE']
EXPECTED = {'svc-de21': SMART + ['RU-3 tunnel DE', 'RU-4 tunnel DE'],
            'svc-se5': SMART + ['RU-5 tunnel SE'], 'svc-mail': SMART}
# FR-SP-04: names with regular expression metacharacters and look-alikes.
SPECIAL = ['RU-1 smart node (12.3GB) [a+b]*?$^|\\',
           'RU-2 smart node `x`',
           'RU-3 smart node "q"',
           'RU-4 smart node',
           'RU-4 smart node - 12.3GB',
           'RU-5 smart node',
           'RU-5 SMART NODE',
           # One name is the end of the other: an unanchored start would match both.
           'RU-6 smart node',
           'XRU-6 smart node']
# Line and tab separators inside names (regexp2 and Python treat them differently).
WHITESPACE = ['RU-7\u0085a smart node', 'RU-8\u2028a smart node',
              'RU-9\u2029a smart node', 'RU-10\ta smart node']

_VERSION_SHOWN = set()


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


def built_names(cfg, names):
    """Subscription names as the builder writes them to proxies, in input order.

    The builder turns U+0085 into a space (pre-existing, same for proxies and
    payload); the other separators must survive unchanged.
    """
    have = {p['name'] for p in cfg['proxies']}
    out = [n if n in have else n.replace('\u0085', ' ') for n in names]
    assert set(out) <= have, (sorted(have), out)
    return out


def mihomo_bin():
    return os.environ.get('MIHOMO_BIN') or shutil.which('mihomo')


def show_version(binary):
    if binary not in _VERSION_SHOWN:
        _VERSION_SHOWN.add(binary)
        r = subprocess.run([binary, '-v'], capture_output=True, text=True, timeout=30)
        sys.stderr.write(f'[mihomo {binary}] {r.stdout.splitlines()[:1]}\n')


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reference_tmp = tempfile.TemporaryDirectory(prefix='v3-sprobe-ref-')
        cls.addClassCleanup(cls.reference_tmp.cleanup)
        cls.reference_builder = Path(cls.reference_tmp.name) / 'builder'
        r = subprocess.run(['git', '-C', str(ROOT), 'show',
                            f'{BASE_COMMIT}:usr/local/sbin/mihomo-build-config'],
                           capture_output=True, check=True, timeout=30)
        cls.reference_builder.write_bytes(r.stdout)

    def prepare(self, sub, services=SERVICES, local=(), rules=None, contract=True):
        tmp = tempfile.TemporaryDirectory(prefix='v3-sprobe-')
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name) / 'base'
        base.mkdir()
        for name in ('config.base.yaml', 'iso3166_alpha2.txt'):
            shutil.copyfile(ROOT / 'etc/mihomo' / name, base / name)
        (base / 'subscription.url').write_text(
            f'file://{base.parent / "sub.txt"}\n')
        if contract:
            (base / 'cascade-contract').write_text('3\n')
        (base / 'routing-rules.yaml').write_text(rules or published(services))
        (base / 'local-rules.yaml').write_text(yaml.safe_dump({'rules': list(local)}))
        self.write_subscription(base, sub)
        return base

    @staticmethod
    def write_subscription(base, sub):
        # A row is (host, name) or (host, name, port).
        rows = [f'vless://00000000-0000-4000-8000-000000000001@{row[0]}:'
                f'{row[2] if len(row) > 2 else 443}'
                f'?security=tls&type=tcp#{quote(row[1])}' for row in sub]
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
        base = self.prepare(subscription(RESERVE_NAMES) if sub is None else sub,
                            **kwargs)
        r = self.run_builder(builder, base)
        self.assertEqual(0, r.returncode, r.stderr)
        return r, base, yaml.safe_load((base / 'config.yaml').read_bytes())

    @staticmethod
    def groups(cfg):
        return {g['name']: g for g in cfg['proxy-groups']}

    @staticmethod
    def svc(cfg):
        return {n: g for n, g in Base.groups(cfg).items() if n.startswith('svc-')}

    def provider(self, cfg):
        providers = cfg.get('proxy-providers') or {}
        self.assertTrue(PROVIDER in providers,
                        f'no proxy-providers.{PROVIDER}, have {sorted(providers)}')
        return providers[PROVIDER]

    def payload_names(self, cfg):
        return [p['name'] for p in self.provider(cfg).get('payload') or []]

    def expressions(self, group):
        self.assertTrue(isinstance(group.get('filter'), str),
                        f"{group['name']}: no filter string")
        return group['filter'].split('`')

    def members(self, cfg, group):
        """Names the provider hands to the group: expressions in order, as mihomo."""
        self.assertEqual([PROVIDER], group.get('use'), group['name'])
        self.assertTrue('proxies' not in group, f"{group['name']}: has proxies")
        payload = self.payload_names(cfg)
        out = []
        for expr in self.expressions(group):
            rx = re.compile(expr)
            out += [n for n in payload if rx.search(n) and n not in out]
        return out

    def assert_members(self, cfg, expected_by_service):
        groups = self.svc(cfg)
        self.assertEqual(set(expected_by_service), set(groups))
        for name, expected in expected_by_service.items():
            with self.subTest(service=name):
                self.assertEqual(expected, self.members(cfg, groups[name]))

    @staticmethod
    def snapshot(base):
        root = str(base.parent).encode()
        return {p.relative_to(base).as_posix(): p.read_bytes().replace(root, b'<SANDBOX>')
                for p in sorted(base.rglob('*')) if p.is_file()}

    def assert_same_as_reference(self, sub, **kwargs):
        """Full black-box equality with the reference: rc, messages, every file."""
        current = self.prepare(sub, **kwargs)
        reference = self.prepare(sub, **kwargs)
        r = self.run_builder(BUILDER, current)
        before = self.run_builder(self.reference_builder, reference)
        self.assertEqual(before.returncode, r.returncode, r.stderr)
        self.assertEqual(before.stdout, r.stdout)
        sandbox = lambda text, base: text.replace(str(base.parent), '<SANDBOX>')
        self.assertEqual(sandbox(before.stderr, reference), sandbox(r.stderr, current))
        self.assertEqual(self.snapshot(reference), self.snapshot(current))
        return before.returncode, current


class SinglePayload(Base):
    def test_FR_SP_01_provider_and_probe(self):
        """FR-SP-01: exactly one inline provider cascade-smart with the single probe."""
        _, _, cfg = self.build(subscription(SMART), services=SERVICES4)
        self.assertEqual([PROVIDER], list(cfg.get('proxy-providers') or {}))
        prov = self.provider(cfg)
        self.assertEqual('inline', prov['type'])
        self.assertEqual({'enable': True, 'url': PROBE_URL, 'interval': 30,
                          'timeout': 5000, 'lazy': False}, prov['health-check'])
        self.assertEqual(sorted(SMART), sorted(self.payload_names(cfg)))

    def test_FR_SP_01_groups_use_provider(self):
        """FR-SP-01: four fallback groups use the provider, no proxies, same probe."""
        _, _, cfg = self.build(subscription(SMART), services=SERVICES4)
        probe = self.provider(cfg)['health-check']
        groups = self.svc(cfg)
        self.assertEqual(set(SERVICES4), set(groups))
        for name, g in groups.items():
            with self.subTest(service=name):
                self.assertEqual('fallback', g['type'])
                self.assertEqual([PROVIDER], g.get('use'))
                self.assertTrue('proxies' not in g, 'group still lists proxies')
                for key in ('url', 'interval', 'timeout', 'lazy'):
                    self.assertEqual(probe[key], g[key], key)
                self.assertEqual(PROBE_URL, g['url'])
                self.assertEqual((30, 5000, False),
                                 (g['interval'], g['timeout'], g['lazy']))

    def test_FR_SP_02_service_members(self):
        """FR-SP-02: members as in FR-SR-01 (smart rows first, same-country reserves)."""
        _, _, cfg = self.build()
        self.assert_members(cfg, EXPECTED)

    def test_FR_SP_02_subscription_order(self):
        """FR-SP-02: order as in FR-SR-02, subscription order, not sorted names."""
        _, _, cfg = self.build(subscription(
            ['RU-4 tunnel DE', 'RU-3 tunnel DE', 'RU-1 smart node']))
        self.assert_members(cfg, {
            'svc-de21': ['RU-1 smart node', 'RU-4 tunnel DE', 'RU-3 tunnel DE'],
            'svc-se5': ['RU-1 smart node'], 'svc-mail': ['RU-1 smart node']})

    def test_FR_SP_02_smart_order_not_sorted(self):
        """FR-SP-02: smart rows keep subscription order too (z before a)."""
        names = ['ZZ smart node', 'PL plain node', 'AA smart node', 'MM smart node']
        _, _, cfg = self.build(subscription(names))
        smart = ['ZZ smart node', 'AA smart node', 'MM smart node']
        self.assert_members(cfg, {s: smart for s in SERVICES})

    def test_FR_SP_02_recognized_tunnels(self):
        """FR-SP-02: members as in FR-SR-03, case, traffic suffix, matching flag."""
        for name in ['RU-3 Tunnel de - 12.3GB', 'TUNNEL DE', '🇩🇪 RU-6 tunnel DE']:
            with self.subTest(name=name):
                _, _, cfg = self.build(subscription(['RU-1 smart node', name]))
                self.assert_members(cfg, {
                    'svc-de21': ['RU-1 smart node', name],
                    'svc-se5': ['RU-1 smart node'], 'svc-mail': ['RU-1 smart node']})

    def test_FR_SP_02_rejected_tunnel_names(self):
        """FR-SP-02: members as in FR-SR-03, loose or foreign tunnels stay out."""
        names = ['RU-3 tunnels DE', 'RU-3 xtunnel DE', 'DE tunnel',
                 'DE-3 tunnel SE', 'RU-3 tunnel DEX', 'RU-3 tunnel DE5',
                 '🇸🇪 RU-3 tunnel DE', 'DE plain node']
        _, _, cfg = self.build(subscription(['RU-1 smart node'] + names))
        groups = self.svc(cfg)
        for service in ('svc-de21', 'svc-mail'):
            self.assertEqual(['RU-1 smart node'], self.members(cfg, groups[service]))

    def test_FR_SP_02_dual_marker_and_duplicates(self):
        """FR-SP-02: members as in FR-SR-03, dual marker once, duplicate name once."""
        names = ['RU-1 smart node', 'RU-3 tunnel DE smart node', 'RU-2 smart node']
        _, _, cfg = self.build(subscription(names))
        self.assert_members(cfg, {s: names for s in SERVICES})
        _, _, cfg = self.build(subscription(
            ['RU-1 smart node', 'RU-3 tunnel DE', 'RU-3 tunnel DE']))
        self.assert_members(cfg, {
            'svc-de21': ['RU-1 smart node', 'RU-3 tunnel DE'],
            'svc-se5': ['RU-1 smart node'], 'svc-mail': ['RU-1 smart node']})

    def test_FR_SP_02_service_country_boundaries(self):
        """FR-SP-02: members as in FR-SR-03, country delimited by digit, hyphen, end."""
        services = ('svc-de21', 'svc-de-chat', 'svc-de', 'svc-mail',
                    'svc-dex', 'svc-zz1')
        names = ['RU-1 smart node', 'RU-3 tunnel DE', 'RU-4 tunnel ZZ']
        _, _, cfg = self.build(subscription(names), services=services)
        expected = {}
        for service in services:
            expected[service] = names[:1]
            if service in ('svc-de21', 'svc-de-chat', 'svc-de'):
                expected[service] = names[:2]
            elif service == 'svc-zz1':
                expected[service] = [names[0], names[2]]
        self.assert_members(cfg, expected)

    def test_FR_SP_03_payload_is_union_of_members(self):
        """FR-SP-03: payload = members of all groups once, no foreign tunnel."""
        names = RESERVE_NAMES + ['RU-9 plain node']
        _, _, cfg = self.build(subscription(names), services=('svc-de21', 'svc-mail'))
        payload = self.payload_names(cfg)
        self.assertEqual(len(payload), len(set(payload)), payload)
        self.assertEqual({'RU-1 smart node', 'RU-2 smart node',
                          'RU-3 tunnel DE', 'RU-4 tunnel DE'}, set(payload))
        self.assertNotIn('RU-5 tunnel SE', payload)
        self.assertNotIn('RU-9 plain node', payload)

    def test_FR_SP_03_union_over_all_services(self):
        """FR-SP-03: with the SE service the SE reserve joins, smart nodes stay single."""
        _, _, cfg = self.build()
        payload = self.payload_names(cfg)
        self.assertEqual(len(payload), len(set(payload)), payload)
        self.assertEqual(set(RESERVE_NAMES), set(payload))
        union = [n for g in self.svc(cfg).values() for n in self.members(cfg, g)]
        self.assertEqual(set(union), set(payload))

    def test_FR_SP_03_payload_fields_equal_proxies(self):
        """FR-SP-03: each payload item equals the proxies item of the same name."""
        names = RESERVE_NAMES + ['RU-9 plain node']
        _, _, cfg = self.build(subscription(names), services=('svc-de21', 'svc-mail'))
        by_name = {p['name']: p for p in cfg['proxies']}
        self.assertEqual(len(cfg['proxies']), len(by_name))
        items = self.provider(cfg)['payload']
        self.assertTrue(items)
        for item in items:
            with self.subTest(name=item['name']):
                self.assertIn(item['name'], by_name)
                self.assertEqual(by_name[item['name']], item)

    def test_FR_SP_03_proxies_stay_complete(self):
        """FR-SP-03: proxies keep every subscription node, payload or not."""
        names = RESERVE_NAMES + ['RU-9 plain node']
        _, _, cfg = self.build(subscription(names), services=('svc-de21', 'svc-mail'))
        self.assertEqual(sorted(names), sorted(p['name'] for p in cfg['proxies']))
        self.provider(cfg)

    def test_FR_SP_04_special_names_match_exactly_one(self):
        """FR-SP-04: one expression per node, each matches exactly one node."""
        _, _, cfg = self.build(subscription(SPECIAL))
        payload = self.payload_names(cfg)
        self.assertEqual(sorted(SPECIAL), sorted(payload))
        for name, g in self.svc(cfg).items():
            exprs = self.expressions(g)
            self.assertEqual(len(SPECIAL), len(exprs), name)
            for i, (expr, node) in enumerate(zip(exprs, SPECIAL)):
                with self.subTest(service=name, node=node):
                    hits = [n for n in payload if re.search(expr, n)]
                    self.assertEqual([node], hits, f'expression {i}: {expr!r}')
            self.assertEqual(SPECIAL, self.members(cfg, g), name)

    def test_FR_SP_04_whitespace_names_match_exactly_one(self):
        """FR-SP-04: U+0085, U+2028, U+2029 and tab inside a name stay exact."""
        _, _, cfg = self.build(subscription(WHITESPACE))
        names = built_names(cfg, WHITESPACE)
        payload = self.payload_names(cfg)
        self.assertEqual(sorted(names), sorted(payload))
        for name, g in self.svc(cfg).items():
            exprs = self.expressions(g)
            self.assertEqual(len(names), len(exprs), name)
            for expr, node in zip(exprs, names):
                with self.subTest(service=name, node=node):
                    self.assertEqual([node], [n for n in payload if re.search(expr, n)])
            self.assertEqual(names, self.members(cfg, g), name)

    def test_FR_SP_04_backtick_is_escaped(self):
        """FR-SP-04: backticks in a name are written as \\x60, never raw."""
        _, _, cfg = self.build(subscription(SPECIAL))
        for name, g in self.svc(cfg).items():
            with self.subTest(service=name):
                self.assertEqual(len(SPECIAL), len(self.expressions(g)))
                self.assertEqual(len(SPECIAL) - 1, g['filter'].count('`'))
                self.assertEqual(2, g['filter'].count('\\x60'))

    def test_FR_SP_04_look_alike_pairs_alone(self):
        """FR-SP-04: prefix pair and case-only pair, each expression hits one node."""
        pairs = [['RU-4 smart node', 'RU-4 smart node - 12.3GB'],
                 ['RU-5 smart node', 'RU-5 SMART NODE']]
        for names in pairs:
            with self.subTest(names=names):
                _, _, cfg = self.build(subscription(names))
                payload = self.payload_names(cfg)
                for g in self.svc(cfg).values():
                    exprs = self.expressions(g)
                    self.assertEqual(2, len(exprs))
                    for expr, node in zip(exprs, names):
                        self.assertEqual([node], [n for n in payload
                                                  if re.search(expr, n)])
                    self.assertEqual(names, self.members(cfg, g))

    def test_FR_SP_05_cascade_present_unchanged(self):
        """FR-SP-05: a subscription with a cascade node stays byte-identical."""
        self.assert_same_as_reference(
            [('198.51.100.21', 'DE cascade node')] + subscription(SMART + ['RU-3 tunnel DE']))
        self.assert_same_as_reference(
            [('198.51.100.21', 'DE cascade node')] + subscription(SMART))

    def test_FR_SP_05_no_smart_node_unchanged(self):
        """FR-SP-05: no smart node (select/REJECT) stays byte-identical."""
        rc, base = self.assert_same_as_reference(subscription(['RU-3 tunnel DE']))
        self.assertEqual(0, rc)
        self.assertNotIn('proxy-providers', yaml.safe_load((base / 'config.yaml').read_bytes()))
        self.assert_same_as_reference(subscription(['RU-1 plain node', 'PL b node']))

    def test_FR_SP_05_legacy_path_unchanged(self):
        """FR-SP-05: legacy path (no cascade-contract) stays byte-identical."""
        legacy_rules = ('rules:\n  - "DOMAIN-SUFFIX,a.example,de"\n'
                        '  - "DOMAIN-SUFFIX,b.example,ee"\n  - "MATCH,DIRECT"\n')
        names = [('192.0.2.11', 'DE de node'), ('192.0.2.12', 'EE ee node'),
                 ('192.0.2.13', 'PL pl node')]
        for label, sub in (('plain', names),
                           ('with smart rows', names + subscription(SMART))):
            with self.subTest(case=label):
                rc, base = self.assert_same_as_reference(
                    sub, rules=legacy_rules, contract=False)
                self.assertNotIn('proxy-providers',
                                 yaml.safe_load((base / 'config.yaml').read_bytes()))

    def test_FR_SP_06_sections_unchanged_in_smart_mode(self):
        """FR-SP-06: proxies, rules, group names, listeners, state as the reference."""
        sub = subscription(RESERVE_NAMES + ['RU-9 plain node'])
        local = ['IP-CIDR,203.0.113.201/32,svc-de21']
        _, base, cfg = self.build(sub, local=local)
        r_ref, ref_base, ref = self.build(sub, builder=self.reference_builder, local=local)
        self.assertEqual(ref['proxies'], cfg['proxies'])
        self.assertEqual(ref['rules'], cfg['rules'])
        self.assertEqual(ref.get('listeners'), cfg.get('listeners'))
        self.assertEqual([g['name'] for g in ref['proxy-groups']],
                         [g['name'] for g in cfg['proxy-groups']])
        self.assertEqual((ref_base / 'build-state.json').read_bytes(),
                         (base / 'build-state.json').read_bytes())

    def test_FR_SP_06_messages_and_exit_code_unchanged(self):
        """FR-SP-06: smart mode keeps messages and return code."""
        sub = subscription(RESERVE_NAMES)
        r, base, _ = self.build(sub)
        ref, ref_base, _ = self.build(sub, builder=self.reference_builder)
        self.assertEqual(ref.returncode, r.returncode)
        clean = lambda res, b: res.stderr.replace(str(b.parent), '<SANDBOX>')
        self.assertEqual(clean(ref, ref_base), clean(r, base))
        self.assertEqual(ref.stdout, r.stdout)

    def test_FR_SP_07_rebuild_byte_identical(self):
        """FR-SP-07: rebuilding the same inputs gives the same config.yaml bytes."""
        for label, sub in (('reserve', subscription(RESERVE_NAMES)),
                           ('special names', subscription(SPECIAL))):
            with self.subTest(case=label):
                _, base, _ = self.build(sub)
                before = (base / 'config.yaml').read_bytes()
                r = self.run_builder(BUILDER, base)
                self.assertEqual(0, r.returncode, r.stderr)
                self.assertEqual(before, (base / 'config.yaml').read_bytes())
                again = self.prepare(sub)
                self.assertEqual(0, self.run_builder(BUILDER, again).returncode)
                self.assertEqual(before, (again / 'config.yaml').read_bytes())

    def test_FR_SP_07_independent_of_hash_seed(self):
        """FR-SP-07: member and payload order do not depend on hash randomization."""
        sub = subscription(RESERVE_NAMES + SPECIAL)
        outputs = set()
        for seed in ('0', '1', '12345'):
            base = self.prepare(sub, services=SERVICES4)
            r = self.run_builder(BUILDER, base, PYTHONHASHSEED=seed)
            self.assertEqual(0, r.returncode, r.stderr)
            outputs.add((base / 'config.yaml').read_bytes())
        self.assertEqual(1, len(outputs))


@unittest.skipUnless(mihomo_bin(), 'mihomo binary neither in MIHOMO_BIN nor in PATH: '
                                   'mihomo -t / probe count NOT performed')
class RealMihomo(Base):
    def setUp(self):
        self.binary = mihomo_bin()
        show_version(self.binary)

    def validate(self, base):
        r = subprocess.run([self.binary, '-t', '-d', str(base),
                            '-f', str(base / 'config.yaml')],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(0, r.returncode, r.stdout + r.stderr)

    def test_FR_SP_08_mihomo_accepts_four_services(self):
        """FR-SP-08: mihomo -t accepts the FR-SP-01 input."""
        _, base, cfg = self.build(subscription(SMART), services=SERVICES4)
        self.provider(cfg)
        self.validate(base)

    def test_FR_SP_08_mihomo_accepts_special_names(self):
        """FR-SP-08: mihomo -t accepts the FR-SP-04 input."""
        _, base, cfg = self.build(subscription(SPECIAL))
        self.provider(cfg)
        self.validate(base)

    # FR-SP-09: a local TCP server stands in for a node, accepts and stays silent.
    def start_mihomo(self, builder, names, services):
        """Build for silent local nodes and start mihomo with a free API port.

        Returns (base, api_port, nodes). Generated proxies and groups are kept;
        only what would bind fixed ports is replaced.
        """
        nodes = [SilentNode() for _ in names]
        for node in nodes:
            self.addCleanup(node.close)
        sub = [('127.0.0.1', n, node.port) for n, node in zip(names, nodes)]
        base = self.prepare(sub, services=services)
        r = self.run_builder(builder, base)
        self.assertEqual(0, r.returncode, r.stderr)
        cfg = yaml.safe_load((base / 'config.yaml').read_bytes())
        for key in ('socks-port', 'listeners', 'tun', 'sniffer', 'dns', 'secret'):
            cfg.pop(key, None)
        api = free_port()
        cfg['mixed-port'] = free_port()
        cfg['external-controller'] = f'127.0.0.1:{api}'
        run_cfg = base / 'run.yaml'
        run_cfg.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False))
        home = base.parent / 'home'
        home.mkdir()
        log = open(base.parent / 'mihomo.log', 'wb')
        self.addCleanup(log.close)
        proc = subprocess.Popen([self.binary, '-d', str(home), '-f', str(run_cfg)],
                                stdout=log, stderr=subprocess.STDOUT)
        self.addCleanup(stop_process, proc)
        self.proc, self.log_path = proc, base.parent / 'mihomo.log'
        return base, api, nodes

    def count_connections(self, builder, window=3.0):
        _, _, nodes = self.start_mihomo(builder, SMART, SERVICES4)
        time.sleep(window)
        self.assertIsNone(self.proc.poll(), self.log_path.read_text())
        return [node.count for node in nodes]

    @staticmethod
    def api_get(port, path):
        url = f'http://127.0.0.1:{port}{path}'
        with urllib.request.urlopen(url, timeout=5) as resp:
            return json.load(resp)

    def live_groups(self, api, services):
        """Return {group: members} as mihomo reports them.

        The controller can answer before the configuration is applied, so poll
        until every expected group is listed (or give up and report what is there).
        """
        deadline = time.time() + 15
        while True:
            self.assertIsNone(self.proc.poll(), self.log_path.read_text())
            out = {}
            try:
                for name, item in self.api_get(api, '/proxies')['proxies'].items():
                    if 'all' in item:
                        out[name] = self.api_get(
                            api, '/proxies/' + urllib.parse.quote(name, safe=''))['all']
            except OSError:
                out = {}
            if all(s in out for s in services) or time.time() > deadline:
                return out
            time.sleep(0.2)

    def assert_live_members(self, names, services):
        """Every svc-* group lists exactly `names` in order; COMPATIBLE nowhere."""
        _, api, _ = self.start_mihomo(BUILDER, names, services)
        live = self.live_groups(api, services)
        for service in services:
            with self.subTest(service=service):
                self.assertEqual(names, live.get(service))
        for group, members in live.items():
            with self.subTest(group=group):
                self.assertNotIn('COMPATIBLE', members)

    def test_FR_SP_01_live_members_four_services(self):
        """FR-SP-01: mihomo reports the group members of the FR-SP-01 input."""
        self.assert_live_members(SMART, SERVICES4)

    def test_FR_SP_04_live_members_special_names(self):
        """FR-SP-04: mihomo reports each special-name group in expression order."""
        self.assert_live_members(SPECIAL, SERVICES)

    def test_FR_SP_04_live_members_whitespace_names(self):
        """FR-SP-04: names with U+0085, U+2028, U+2029 and a tab resolve exactly."""
        _, _, cfg = self.build(subscription(WHITESPACE))
        self.assert_live_members(built_names(cfg, WHITESPACE), SERVICES)

    def test_FR_SP_09_reference_opens_one_connection_per_group(self):
        """FR-SP-09: the reference builder gives four connections per node."""
        self.assertEqual([4, 4], self.count_connections(self.reference_builder))

    def test_FR_SP_09_one_connection_per_node(self):
        """FR-SP-09: two nodes, four services, exactly one connection per node."""
        self.assertEqual([1, 1], self.count_connections(BUILDER))


class SilentNode:
    """Accepts TCP connections on 127.0.0.1 and never answers; counts accepts."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(('127.0.0.1', 0))
        self.sock.listen(64)
        self.sock.settimeout(0.1)
        self.port = self.sock.getsockname()[1]
        self.count = 0
        self.conns = []
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        while not self.stopped.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            self.conns.append(conn)
            self.count += 1

    def close(self):
        self.stopped.set()
        self.thread.join(2)
        for conn in self.conns:
            conn.close()
        self.sock.close()


def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def stop_process(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


class NeighborSuites(unittest.TestCase):
    def test_FR_SP_10_neighboring_suites_pass(self):
        """FR-SP-10: v3-smart-fallback.py and v3-smart-reserve.py pass as adapted.

        The rest of tests/ needs a separate run outside this file.
        """
        for name in ('v3-smart-fallback.py', 'v3-smart-reserve.py'):
            with self.subTest(suite=name):
                r = subprocess.run(['nice', '-n', '19', sys.executable,
                                    str(ROOT / 'tests' / name)],
                                   capture_output=True, text=True, timeout=600)
                self.assertEqual(0, r.returncode, r.stdout + r.stderr)
                sys.stderr.write(r.stderr.splitlines()[-1] + '\n')


class RotGuard(unittest.TestCase):
    def test_every_criterion_has_a_tagged_test(self):
        names = [n for cls in (SinglePayload, RealMihomo, NeighborSuites)
                 for n in dir(cls) if n.startswith('test_')]
        for i in range(1, 11):
            tag = f'test_FR_SP_{i:02d}_'
            self.assertTrue(any(n.startswith(tag) for n in names), tag)


if __name__ == '__main__':
    unittest.main(verbosity=2)
