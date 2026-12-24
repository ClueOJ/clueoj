"""Exercise the shipped login and ticket locations on a private Unix socket."""
import http.client
import shutil
import socket
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from urllib.parse import quote


LOGIN_TARGET = '/accounts/login/?next=/tickets/new'


class LocalConnection(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(3)
        self.sock.connect(self.host)


@unittest.skipUnless(shutil.which('nginx'), 'requires nginx')
class IssueLoginTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(dir='/tmp')
        cls.addClassCleanup(tmp.cleanup)
        root = Path(tmp.name)
        cls.sock = root / 'http.sock'
        include = Path(__file__).resolve().parents[1] / 'conf.d' / 'clueoj-issue-login.inc'
        (root / 'nginx.conf').write_text('''
            daemon off;
            master_process off;
            pid nginx.pid;
            error_log stderr error;
            events { worker_connections 32; }
            http {
                access_log off;
                client_body_temp_path body;
                proxy_temp_path proxy;
                fastcgi_temp_path fastcgi;
                uwsgi_temp_path uwsgi;
                scgi_temp_path scgi;
                server {
                    listen unix:http.sock;
                    root empty;
                    include "INCLUDE_PATH";
                    location / { try_files "" @uwsgi; }
                    location @uwsgi {
                        add_header X-Method $request_method;
                        add_header X-Target $request_uri;
                        return 204;
                    }
                }
            }
        '''.replace('INCLUDE_PATH', str(include)).replace('unix:http.sock', 'unix:' + str(cls.sock)))
        proc = subprocess.Popen(['nginx', '-p', tmp.name + '/', '-c', 'nginx.conf', '-e', 'stderr'])
        cls.addClassCleanup(proc.wait, 5)
        cls.addClassCleanup(proc.terminate)
        for _ in range(150):
            if cls.sock.exists():
                return
            if proc.poll() is not None:
                break
            time.sleep(.02)
        raise RuntimeError('nginx did not start')

    def check(self, method, path, redirect=None):
        client = LocalConnection(str(self.sock))
        try:
            client.request(method, path, headers={'Host': 'oj.clue.edu.vn'})
            response = client.getresponse()
            self.assertEqual(response.status, 302 if redirect else 204, (method, path))
            if redirect:
                self.assertEqual(response.getheader('Location'), redirect)
                self.assertEqual(response.getheader('Cache-Control'), 'private, no-store')
                self.assertEqual(response.getheader('Referrer-Policy'), 'no-referrer')
            else:
                self.assertEqual(response.getheader('X-Method'), method)
                self.assertEqual(response.getheader('X-Target'), path)
        finally:
            client.close()

    def test_recursive_only(self):
        for domain in ('oj.clue.edu.vn', 'clue.id.vn', 'oj.clue.id.vn', 'other.example'):
            for safe in ('/', ''):
                path = '/user/sample/streaks/?year=2026&day=2026-10-30'
                for depth in range(1, 11):
                    ticket = '/tickets/new?issue_url=' + quote('https://' + domain + path, safe=safe)
                    path = '/accounts/login/?next=' + quote(ticket)
                    for method in ('GET', 'HEAD', 'POST'):
                        nested = depth > 1 and method != 'POST' and domain != 'other.example'
                        self.check(method, ticket, '/tickets/new' if nested else None)
                        self.check(method, path, LOGIN_TARGET if nested else None)

    def test_ticket_requires_one_unambiguous_local_chain(self):
        ticket = ('/tickets/new?issue_url=https%3A//oj.clue.edu.vn/accounts/login/'
                  '%3Fnext%3D/tickets/new%253Fissue_url%253Dhttps%25253A//oj.clue.edu.vn/')
        self.check('GET', ticket.replace('/tickets/new%', '%252ftickets%252fnew%'), '/tickets/new')
        self.check('HEAD', ticket.replace('%3F', '%3f').replace('%3D', '%3d'), '/tickets/new')
        for path in (
            '/tickets/new', '/tickets/new?issue_url=', '/tickets/new?issue_url=/accounts/login/',
            ticket.replace('/tickets/new?', '/tickets/new/?'),
            ticket.replace('/tickets/new?', '/problem/sample/tickets/new?'),
            ticket.replace('oj.clue.edu.vn', 'oj.clue.edu.vn.example'),
            ticket.replace('oj.clue.edu.vn', 'oj.clue.edu.vn@other.example'),
            ticket.replace('/accounts/login/', '/login/google-oauth2/'),
            ticket.replace('next%3D', 'page%3D'),
            ticket.replace('next%3D/', 'next%3D/problem/sample/'),
            ticket.replace('issue_url=', 'page=1&issue_url='),
            ticket + '&page=1', ticket + '&issue_url=/problems/', ticket + ';issue_url=/problems/',
        ):
            for method in ('GET', 'HEAD'):
                self.check(method, path)
        for method in ('POST', 'PUT', 'OPTIONS'):
            self.check(method, ticket)

    def test_regular_login_and_clean_destination(self):
        for target in ('', '/user', '/tickets/new', '/problem/sample/tickets/new',
                       '/problems/?search=issue_url&page=4', '/accounts/login/?next=/tickets/new'):
            for method in ('GET', 'HEAD', 'POST'):
                self.check(method, '/accounts/login/?next=' + quote(target))
        self.check('GET', '/accounts/login/')

    def test_reencoded_separators(self):
        path = ('/accounts/login/?next=/tickets/new%3Fissue_url%3Dhttps%3A//oj.clue.edu.vn'
                '/accounts/login/%253Fnext%253D/tickets/new%253Fissue_url%253Dhttps%253A//oj.clue.edu.vn/')
        self.check('GET', path, LOGIN_TARGET)
        self.check('HEAD', path, LOGIN_TARGET)
        self.check('POST', path)
        self.check('GET', path.replace('oj.clue.edu.vn', 'oj.clue.edu.vn.example'))
        self.check('GET', path.replace('next=', 'page='))
        self.check('GET', path.replace('next=', 'next=/status/&page='))


if __name__ == '__main__':
    unittest.main()
