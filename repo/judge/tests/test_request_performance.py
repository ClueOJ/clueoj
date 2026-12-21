import json
from datetime import timedelta

from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.test import RequestFactory, TestCase
from django.utils import timezone

from judge.models import ContestParticipation, NavigationBar, Profile
from judge.models.tests.util import create_contest, create_problem, create_user
from judge.template_context import NAVIGATION_BAR_CACHE_KEY, general_info
from judge.utils.problems import user_editable_ids, user_tester_ids
from judge.views.select2 import UserSearchSelect2View, UserSelect2View


class Select2PaginationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        for index in range(20):
            create_user(f'perf_picker_{index:02d}')
        create_user('perf_picker_extra')

    def page(self, view, term, page=1):
        request = RequestFactory().get('/picker/', {'term': term, 'page': page})
        request.user = AnonymousUser()
        return json.loads(view.as_view()(request).content)

    def test_full_and_partial_pages_use_one_query_each(self):
        for view in (UserSearchSelect2View, UserSelect2View):
            with self.subTest(view=view.__name__):
                with self.assertNumQueries(1):
                    first = self.page(view, 'perf_picker_')
                self.assertEqual(len(first['results']), 20)
                self.assertTrue(first['more'])

                with self.assertNumQueries(1):
                    second = self.page(view, 'perf_picker_', 2)
                self.assertEqual(len(second['results']), 1)
                self.assertFalse(second['more'])
                self.assertEqual(second, self.page(view, 'perf_picker_', 'last'))

                with self.assertNumQueries(1):
                    exact = self.page(view, 'perf_picker_0')
                self.assertEqual(len(exact['results']), 10)
                self.assertFalse(exact['more'])

                with self.assertNumQueries(1):
                    empty = self.page(view, 'perf_picker_missing')
                self.assertEqual(empty, {'results': [], 'more': False})


class SubmissionRoleScopeTests(TestCase):
    def test_editor_and_tester_roles_are_scoped_to_requested_problems(self):
        user = create_user('perf_roles', user_permissions=('edit_own_problem',))
        editor = create_problem('perf_editor', authors=[user.username])
        tester = create_problem('perf_tester', testers=[user.username])
        outside = create_problem('perf_outside', curators=[user.username], testers=[user.username])
        page_ids = {editor.pk, tester.pk}

        self.assertEqual(user_editable_ids(user.profile, page_ids), {editor.pk})
        self.assertEqual(user_tester_ids(user.profile, page_ids), {tester.pk})
        self.assertEqual(user_editable_ids(user.profile, {outside.pk}), {outside.pk})
        self.assertEqual(user_tester_ids(user.profile, {outside.pk}), {outside.pk})


class CurrentContestQueryTests(TestCase):
    def test_public_participation_loads_with_its_contest(self):
        user = create_user('perf_contestant')
        now = timezone.now()
        contest = create_contest(key='perf_contest', is_visible=True,
                                 start_time=now - timedelta(hours=1), end_time=now + timedelta(hours=1))
        participation = ContestParticipation.objects.create(contest=contest, user=user.profile)
        Profile.objects.filter(pk=user.profile.pk).update(current_contest=participation)
        profile = Profile.objects.select_related('user').get(pk=user.profile.pk)

        with self.assertNumQueries(1):
            profile.update_contest()
            self.assertEqual(profile.current_contest.pk, participation.pk)
            self.assertEqual(profile.current_contest.contest.pk, contest.pk)


class NavigationCacheTests(TestCase):
    def setUp(self):
        cache.delete(NAVIGATION_BAR_CACHE_KEY)
        self.addCleanup(cache.delete, NAVIGATION_BAR_CACHE_KEY)

    def navigation(self, path):
        request = RequestFactory().get(path)
        request.user = AnonymousUser()
        context = general_info(request)
        return [item.label for item in context['nav_bar']], list(context['nav_tab'])

    def test_warm_tree_preserves_path_fallback_and_invalidates_on_commit(self):
        root = NavigationBar.objects.create(
            key='perf_root', label='Root', path='/section', regex=r'^/section$', order=1,
        )
        child = NavigationBar.objects.create(key='perf_child', label='Child', path='/section/item', regex=r'^never$',
                                              order=1, parent=root)
        with self.assertNumQueries(1):
            self.assertEqual(self.navigation('/section/item'), (['Root', 'Child'], ['perf_root', 'perf_child']))
        with self.assertNumQueries(0):
            self.assertEqual(self.navigation('/section/item'), (['Root', 'Child'], ['perf_root', 'perf_child']))

        with self.captureOnCommitCallbacks(execute=True):
            child.label = 'Updated'
            child.save()
        self.assertEqual(self.navigation('/section/item'), (['Root', 'Updated'], ['perf_root', 'perf_child']))

        with self.captureOnCommitCallbacks(execute=True):
            child.delete()
        self.assertEqual(self.navigation('/section/item'), (['Root'], ['perf_root']))
