"""Qualification of common Chromebook installation failures."""
import json
import os
import shutil
import socket
import subprocess
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

DIST = Path(__file__).resolve().parents[1] / 'dist'

def port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]

class LaunchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.dist = self.root / 'dist'
        shutil.copytree(DIST, self.dist, ignore=shutil.ignore_patterns('*.zip', '__pycache__'))
        self.env = os.environ.copy()
        self.env['XDG_DATA_HOME'] = str(self.root / 'data')
    def tearDown(self): self.tmp.cleanup()
    def command(self, *args):
        return subprocess.run(['python3', 'atelier_local.py', *args], cwd=self.dist, env=self.env, capture_output=True, text=True, timeout=20)
    def test_repairs_lost_execute_permission_on_bundled_orch(self):
        orch = self.dist / 'nimgraph/bin/orch'
        orch.chmod(0o644)
        p = subprocess.Popen(['sh', 'lancer.sh', '--port', str(port())], cwd=self.dist, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertIn('Atelier', p.stdout.readline())
            self.assertTrue(os.access(orch, os.X_OK))
        finally:
            p.terminate(); p.wait(timeout=10); p.stdout.close(); p.stderr.close()
    def test_reports_invalid_executable_instead_of_starting_silently(self):
        orch = self.dist / 'nimgraph/bin/orch'
        orch.write_bytes(b'Not a Linux executable\n'); orch.chmod(0o755)
        p = self.command()
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('Impossible de lancer le moteur orch', p.stderr)
        self.assertIn('Processeur Linux', p.stderr)
    def test_preserves_failure_explanation_from_dynamic_loader(self):
        orch = self.dist / 'nimgraph/bin/orch'
        orch.write_text("#!/bin/sh\necho 'GLIBC_2.34 not found' >&2\nexit 1\n")
        orch.chmod(0o755)
        p = self.command()
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('GLIBC_2.34 not found', p.stderr)
    def test_arm_host_selects_bundled_arm_binary(self):
        # Substitute the host-native binary as an ARM-named test double so the
        # selection can be exercised on x86 without claiming ARM execution.
        original = self.dist/'nimgraph/bin/orch'
        arm = self.dist/'nimgraph/bin/orch-arm64'
        shutil.copy2(original, arm)
        original.unlink()
        code = "import platform,runpy; platform.machine=lambda:'aarch64'; runpy.run_path('atelier_local.py',run_name='__main__')"
        n = port()
        p = subprocess.Popen(['python3','-c',code,'--port',str(n)],cwd=self.dist,env=self.env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        try:
            self.assertIn('Atelier',p.stdout.readline())
            info=json.load(urllib.request.urlopen('http://127.0.0.1:'+str(n)+'/api/capabilities'))
            self.assertIn('run_routed',info['operations'])
        finally:
            p.terminate();p.wait(timeout=10);p.stdout.close();p.stderr.close()

    def test_http_diagnostic_when_executable_disappears_or_is_invalid(self):
        n = port(); base = 'http://127.0.0.1:' + str(n)
        p = subprocess.Popen(['python3', 'atelier_local.py', '--port', str(n)], cwd=self.dist, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertIn('Atelier', p.stdout.readline())
            token = json.load(urllib.request.urlopen(base+'/api/capabilities'))['token']
            graph = json.loads((self.dist/'tableaux/mon_assistant.json').read_text())
            orch = self.dist/'nimgraph/bin/orch'
            for missing, phrase in ((True, 'introuvable'), (False, 'architecture')):
                if missing: orch.unlink()
                else: orch.write_bytes(b'Not a Linux executable\n'); orch.chmod(0o755)
                req = urllib.request.Request(base+'/api/run_mock', json.dumps({'graph':graph,'prompt':'Bonjour'}).encode(), headers={'Origin':base,'Content-Type':'application/json','X-Atelier-Token':token})
                with self.assertRaises(urllib.error.HTTPError) as err: urllib.request.urlopen(req)
                message = json.load(err.exception)['error']
                self.assertIn(phrase, message)
                self.assertNotIn(str(self.root), message)
        finally:
            p.terminate(); p.wait(timeout=10); p.stdout.close(); p.stderr.close()

    def test_does_not_change_permissions_of_explicit_executable(self):
        external = self.root / 'external-orch'
        external.write_text('#!/bin/sh\nexit 0\n'); external.chmod(0o644)
        p = self.command('--orch', str(external))
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(external.stat().st_mode & 0o777, 0o644)

if __name__ == '__main__': unittest.main()
