from html import unescape
from re import search

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from judge.models.mcp import MCPAction, MCPRequestLog, MCPToken
from judge.models.tests.util import create_user
from judge.utils.mcp import secret_digest


class MCPAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = create_user(username='mcp_superuser', is_staff=True, is_superuser=True)
        cls.staff = create_user(username='mcp_staff', is_staff=True, user_permissions=[
            'view_mcptoken', 'add_mcptoken', 'change_mcptoken', 'view_mcprequestlog',
        ])

    def test_staff_cannot_open_or_manage_mcp(self):
        self.client.force_login(self.staff)
        index = self.client.get(reverse('admin:index'))
        self.assertEqual(index.status_code, 200)
        for view in ('mcptoken_changelist', 'mcptoken_add', 'mcprequestlog_changelist'):
            url = reverse('admin:judge_' + view)
            self.assertNotContains(index, url)
            self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.post(reverse('admin:judge_mcptoken_add'), {}).status_code, 403)

    def test_admin_creates_and_revokes_named_scoped_token(self):
        self.client.force_login(self.admin)
        tokens_url = reverse('admin:judge_mcptoken_changelist')
        self.assertContains(self.client.get(reverse('admin:index')), tokens_url)
        self.assertContains(self.client.get(tokens_url), reverse('admin:judge_mcprequestlog_changelist'))
        scopes = [MCPAction.READ_DRAFT, MCPAction.READ_REPORT, MCPAction.UPLOAD_IMAGE,
                  MCPAction.SUBMIT_SOLUTION, MCPAction.READ_SUBMISSION]
        response = self.client.post(reverse('admin:judge_mcptoken_add'), {
            'name': 'QA client', 'owner': self.admin.pk,
            'scopes': scopes,
            'expires_at_0': '2099-01-01', 'expires_at_1': '10:00:00',
            '_save': 'Save',
        })
        self.assertContains(response, 'MCP token created')
        self.assertIn('no-store', response['Cache-Control'])
        secret = unescape(search(r'id="mcp-token-secret"[^>]*value="([^"]+)"',
                                 response.content.decode()).group(1))
        token = MCPToken.objects.get(name='QA client')
        self.assertEqual(token.owner, self.admin)
        self.assertCountEqual(token.scopes, scopes)
        self.assertEqual(token.secret_digest, secret_digest(secret))
        self.assertNotContains(self.client.get(tokens_url), secret)
        self.assertNotContains(self.client.get(reverse('admin:judge_mcptoken_change', args=[token.pk])), secret)
        self.assertEqual(self.client.post(tokens_url, {
            'action': 'revoke_tokens', '_selected_action': [token.pk], 'index': 0,
        }).status_code, 302)
        token.refresh_from_db()
        self.assertIsNotNone(token.revoked_at)
        result = self.client.get(reverse('authoring_get_draft', args=['missing']),
                                 HTTP_X_CLUEOJ_AUTHORING_TOKEN=secret)
        self.assertEqual(result.status_code, 401)
        self.assertContains(self.client.get(reverse('admin:judge_mcprequestlog_changelist')), 'QA client')

    def test_logs_are_viewable_but_immutable_from_admin(self):
        self.client.force_login(self.admin)
        token = MCPToken.objects.create(name='Audit test', owner=self.admin, secret_digest='f' * 64,
                                        scopes=[MCPAction.READ_REPORT])
        now = timezone.now()
        log = MCPRequestLog.objects.create(token=token, actor_name=self.admin.username, action=MCPAction.READ_REPORT,
                                           first_called_at=now, last_called_at=now, status_code=200,
                                           total_duration_ms=13, problem_code='example')
        detail = reverse('admin:judge_mcprequestlog_change', args=[log.pk])
        self.assertContains(self.client.get(detail), 'example')
        self.assertEqual(self.client.post(detail, {}).status_code, 403)
        self.assertEqual(self.client.get(reverse('admin:judge_mcprequestlog_delete', args=[log.pk])).status_code, 403)
