#!/usr/bin/env python3
"""Offline transport regressions. All process clients use synthetic mocks."""
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

SCRIPTS = Path(__file__).resolve().parent
SKILL = SCRIPTS.parents[1] / 'make-bot-ui' / 'SKILL.md'

MOCK = '''#!/usr/bin/env python3
import json, os, pathlib, sys
name = pathlib.Path(sys.argv[0]).name
args = sys.argv[1:]
with open(os.environ['CALLS'], 'a') as out:
    out.write(json.dumps({'client': name, 'args': args, 'ssh': os.getenv('GIT_SSH_COMMAND'),
        'variant': os.getenv('GIT_SSH_VARIANT'), 'tls': os.getenv('GIT_SSL_VERSION'),
        'protocols': os.getenv('GIT_ALLOW_PROTOCOL')}) + '\\n')
if name == 'git':
    if args == ['remote', 'get-url', 'origin']: print(os.environ['ORIGIN'])
    elif args == ['version']: print(os.getenv('VERSION', 'git version 2.56.1'))
    elif args[:2] == ['config', '--get']:
        value = os.getenv('CONFIG_' + args[2].replace('.', '_'))
        if value is None: sys.exit(1)
        print(value)
    elif 'fetch' in args: sys.exit(int(os.getenv('FETCH_EXIT', '0')))
    else: sys.exit(99)
elif name == 'ssh':
    assert args == ['-F', '/dev/null', '-Q', 'kex']
    print(os.getenv('KEX', 'mlkem768x25519-sha256\\ncurve25519-sha256'))
elif name == 'curl':
    if '--version' in args: print(os.getenv('CURL_VERSION', 'curl 8.23.0 OpenSSL/4.1.1'))
    else:
        pathlib.Path(args[args.index('--output') + 1]).write_text('synthetic installer fixture')
        sys.exit(int(os.getenv('CURL_EXIT', '0')))
elif name == 'sudo':
    assert args[0] == 'sh'
    assert pathlib.Path(args[1]).read_text() == 'synthetic installer fixture'
'''


class Policy(unittest.TestCase):
    def setUp(self):
        # No HOME/profile/token state is inherited or repurposed. No real client runs.
        self.temp = tempfile.TemporaryDirectory(dir=os.environ['TMPDIR'])
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for client in ('git', 'ssh', 'curl', 'sudo'):
            path = self.root / client
            path.write_text(MOCK)
            path.chmod(0o700)
        self.env = {'PATH': f'{self.root}:/usr/bin:/bin', 'TMPDIR': str(self.root),
                    'CALLS': str(self.root / 'calls'), 'ORIGIN': 'ssh://git@example.invalid/repo'}

    def calls(self, client):
        path = self.root / 'calls'
        return [c for c in map(json.loads, path.read_text().splitlines()) if c['client'] == client]

    def fetch(self, *args, **env):
        return subprocess.run(['bash', str(SCRIPTS / 'fetch-audit-origin.sh'), *args],
                              env=self.env | env, text=True, capture_output=True)

    def test_ssh_uses_only_supported_hybrids(self):
        result = self.fetch(KEX='curve25519-sha256\nsntrup761x25519-sha512\nmlkem768x25519-sha256')
        self.assertEqual(result.returncode, 0, result.stderr)
        call = [c for c in self.calls('git') if 'fetch' in c['args']][0]
        self.assertEqual(call['args'], ['fetch', 'origin', 'main', '--quiet'])
        self.assertEqual(call['ssh'], 'ssh -oKexAlgorithms=mlkem768x25519-sha256,sntrup761x25519-sha512')
        self.assertEqual(call['variant'], 'ssh')

    def test_selected_base_refspec_is_preserved(self):
        refspec = "+refs/heads/integration:refs/remotes/origin/integration"
        self.assertEqual(self.fetch(refspec).returncode, 0)
        call = [c for c in self.calls("git") if "fetch" in c["args"]][0]
        self.assertEqual(call["args"], ["fetch", "origin", refspec, "--quiet"])

    def test_scp_origin_uses_hybrid_policy(self):
        self.assertEqual(self.fetch(ORIGIN='git@example.invalid:repo').returncode, 0)
        self.assertEqual(len(self.calls('ssh')), 1)

    def test_classical_only_client_cannot_fetch(self):
        result = self.fetch(KEX='curve25519-sha256')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('upgrade the client', result.stderr)
        self.assertFalse(any('fetch' in c['args'] for c in self.calls('git')))

    def test_custom_ssh_commands_are_not_overwritten_or_run(self):
        for env in ({'GIT_SSH_COMMAND': 'synthetic-command'}, {'GIT_SSH': 'synthetic-command'},
                    {'CONFIG_core_sshCommand': 'synthetic-command'}, {'GIT_SSH_VARIANT': 'plink'}):
            result = self.fetch(**env)
            self.assertNotEqual(result.returncode, 0)
        self.assertFalse(any('fetch' in c['args'] for c in self.calls('git')))

    def test_failed_handshake_has_no_retry(self):
        result = self.fetch(FETCH_EXIT='128')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('hybrid-only SSH fetch failed', result.stderr)
        self.assertEqual(sum('fetch' in c['args'] for c in self.calls('git')), 1)

    def test_https_tls_and_redirect_policy_overrides_weak_environment(self):
        result = self.fetch(ORIGIN='https://example.invalid/repo', GIT_SSL_VERSION='', GIT_ALLOW_PROTOCOL='http')
        self.assertEqual(result.returncode, 0, result.stderr)
        call = [c for c in self.calls('git') if 'fetch' in c['args']][0]
        self.assertEqual(call['tls'], 'tlsv1.3')
        self.assertEqual(call['protocols'], 'https')
        self.assertIn('protocol.allow=never', call['args'])
        self.assertIn('protocol.https.allow=always', call['args'])
        self.assertNotIn('http.followRedirects=false', call['args'])
        self.assertIn('not PQ', result.stderr)

    def test_old_git_cannot_silently_ignore_https_policy(self):
        result = self.fetch(ORIGIN='https://example.invalid/repo', VERSION='git version 2.55.0')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(any('fetch' in c['args'] for c in self.calls('git')))

    def test_local_and_deliberate_http_origins_keep_their_transport(self):
        for origin in ('/synthetic/local', 'http://127.0.0.1/repo'):
            self.assertEqual(self.fetch(ORIGIN=origin).returncode, 0)
        calls = [c for c in self.calls('git') if 'fetch' in c['args']]
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(c['ssh'] is None and c['tls'] is None for c in calls))

    def installer(self, **env):
        snippet = re.search(r'```bash\n(.*?)\n```', SKILL.read_text(), re.S)[1]
        return subprocess.run(['bash', '-c', snippet], env=self.env | env, text=True, capture_output=True)

    def test_installer_executes_only_after_download_completes(self):
        result = self.installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        call = self.calls('curl')[-1]['args']
        self.assertEqual(call[0], '-q')
        self.assertEqual(call[call.index('--curves') + 1], 'X25519MLKEM768')
        self.assertEqual(call[call.index('--proto-redir') + 1], '=https')
        self.assertIn('--tlsv1.3', call)
        self.assertEqual(len(self.calls('sudo')), 1)
        self.assertFalse(list(self.root.glob('tailscale-install.*')))

    def test_failed_or_partial_download_is_never_executed(self):
        result = self.installer(CURL_EXIT='35')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.calls('sudo'))
        self.assertFalse(list(self.root.glob('tailscale-install.*')))

    def test_unsupported_curl_backend_stops_before_download(self):
        result = self.installer(CURL_VERSION='curl 8.23.0 Schannel')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(self.calls('curl')), 1)
        self.assertFalse(self.calls('sudo'))


if __name__ == '__main__':
    unittest.main(verbosity=2)
