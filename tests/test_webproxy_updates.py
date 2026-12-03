import unittest
from unittest import mock

from managers import webproxy_updates as w

PIN = 'c8adb8b7c6b7fc46c12ae3acb68be9070c26a8e8'
OLD = 'f7a6acc4d536a787d442fd7df3ba4ebfd728f406'
B = 'sha256:' + 'b' * 64
C = 'sha256:' + 'c' * 64
UPSTREAM = {'digests': {'backend': B, 'caddy': C}, 'head': {'sha': PIN}, 'pin_to_head': {'ahead_by': 0}}


class ParseTests(unittest.TestCase):
    def test_parse_ref(self):
        self.assertEqual(w.parse_ref(f'FROM x\nARG TPROXY_REF={PIN}\n'), PIN)
        self.assertEqual(w.parse_ref('ARG TPROXY_REF=ABCDEF1\n'), 'abcdef1')
        self.assertIsNone(w.parse_ref('ARG OTHER=1\n'))
        self.assertIsNone(w.parse_ref(''))

    def test_pinned_ref_is_the_shipped_dockerfile(self):
        self.assertRegex(w.pinned_ref() or '', r'^[0-9a-f]{40}$')

    def test_same_ref_short_and_full(self):
        self.assertTrue(w.same_ref(PIN, 'c8adb8b7'))
        self.assertFalse(w.same_ref(PIN, OLD))
        self.assertFalse(w.same_ref(None, PIN))

    def test_digest_matching(self):
        self.assertEqual(w._digest_of(['caddy@' + C], 'caddy:2-alpine'), C)
        self.assertEqual(w._digest_of(['mirror.gcr.io/library/caddy@' + C], 'caddy:2-alpine'), C)
        self.assertEqual(w._digest_of(['ghcr.io/telemt/telemt@' + B], 'ghcr.io/telemt/telemt:latest'), B)
        self.assertIsNone(w._digest_of(['notcaddy@' + C], 'caddy:2-alpine'))
        self.assertIsNone(w._digest_of(['someone/telemt@' + B], 'ghcr.io/telemt/telemt:latest'))


@mock.patch.object(w, 'pinned_ref', return_value=PIN)
class SummarizeTests(unittest.TestCase):
    def installed(self, ref, backend=B, caddy=C):
        return {'relay_ref': ref, 'backend_digests': ['ghcr.io/telemt/telemt@' + backend],
                'caddy_digests': ['caddy@' + caddy], 'checked_at': 'x'}

    def test_current_server_has_no_update(self, _):
        s = w.summarize(self.installed(PIN), UPSTREAM)
        self.assertFalse(s['update'])

    def test_old_relay_is_an_update(self, _):
        s = w.summarize(self.installed(OLD), UPSTREAM)
        self.assertTrue(s['update'])
        self.assertTrue(s['relay']['update'])

    def test_stale_image_is_an_update(self, _):
        s = w.summarize(self.installed(PIN, backend='sha256:' + '0' * 64), UPSTREAM)
        self.assertTrue(s['images']['backend']['update'])
        self.assertFalse(s['images']['caddy']['update'])
        self.assertTrue(s['update'])

    def test_unknown_is_not_flagged(self, _):
        self.assertFalse(w.summarize(None, None)['update'])
        self.assertFalse(w.summarize(self.installed(PIN), None)['update'])

    def test_upstream_ahead_is_not_a_server_update(self, _):
        up = dict(UPSTREAM, head={'sha': 'f' * 40}, pin_to_head={'ahead_by': 3, 'commits': []})
        s = w.summarize(self.installed(PIN), up)
        self.assertFalse(s['update'])
        self.assertEqual(s['upstream']['ahead_by'], 3)

    def test_server_ahead_of_pin_is_not_a_downgrade(self, _):
        with mock.patch.object(w, 'cached_compare', return_value={'ahead_by': 0, 'behind_by': 2, 'commits': []}):
            s = w.summarize(self.installed(OLD), UPSTREAM)
        self.assertFalse(s['relay']['update'])


class FakeSSH:
    """Remote files in a dict; `compose build` fails."""
    host = 'fake'

    def __init__(self):
        self.files = {'/opt/amnezia/webproxy/Dockerfile': 'ARG TPROXY_REF=' + OLD + '\n',
                      '/opt/amnezia/webproxy/docker-compose.yml': 'old compose\n',
                      '/opt/amnezia/webproxy/Caddyfile': 'old caddy\n'}

    def run_sudo_command(self, cmd, timeout=None):
        if cmd.startswith('docker ps -a'):
            return 'amnezia-webproxy\n', '', 0
        if cmd.startswith('cat '):
            path = cmd.split()[1]
            return (self.files[path], '', 0) if path in self.files else ('', '', 1)
        if ' build ' in cmd:
            return '', 'build failed', 1
        return '', '', 0

    def upload_file_sudo(self, content, path):
        self.files[path] = content


class UpdateStackTests(unittest.TestCase):
    def test_failed_build_restores_stack_files(self):
        from managers.webproxy_manager import WebProxyManager
        ssh = FakeSSH()
        before = dict(ssh.files)
        with self.assertRaises(RuntimeError):
            WebProxyManager(ssh).update_stack()
        self.assertEqual(ssh.files, before)

    def test_successful_update_reports_progress(self):
        from managers.webproxy_manager import WebProxyManager
        ssh = FakeSSH()
        ssh.run_sudo_command = lambda cmd, timeout=None: (
            ('amnezia-webproxy\n', '', 0) if cmd.startswith('docker ps -a') else ('', '', 0))
        lines = []
        res = WebProxyManager(ssh).update_stack(progress=lines.append)
        self.assertTrue(res['ready'])
        self.assertEqual(lines, res['log'])
        self.assertTrue(any('Building relay' in l for l in lines))
        self.assertEqual(lines[-1], 'Relay is ready')

    def test_second_update_is_refused_while_running(self):
        from managers import webproxy_manager as m
        lock = m._stack_lock('fake')
        lock.acquire()
        try:
            with self.assertRaises(ValueError):
                m.WebProxyManager(FakeSSH()).update_stack()
        finally:
            lock.release()


if __name__ == '__main__':
    unittest.main()
