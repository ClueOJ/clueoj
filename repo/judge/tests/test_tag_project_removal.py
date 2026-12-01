from django.apps import apps
from django.test import SimpleTestCase
from django.urls import NoReverseMatch, reverse


class TagProjectRemovalTests(SimpleTestCase):
    def test_legacy_models_and_routes_are_removed(self):
        for model in ('Tag', 'TagData', 'TagGroup', 'TagProblem'):
            with self.subTest(model=model), self.assertRaises(LookupError):
                apps.get_model('judge', model)

        for name, args in (
            ('tagproblem_list', ()),
            ('tagproblem_detail', ('example',)),
            ('tagproblem_assign', ('example',)),
            ('tag_select2', ()),
            ('taggroup_select2', ()),
            ('admin:judge_tagproblem_changelist', ()),
        ):
            with self.subTest(route=name), self.assertRaises(NoReverseMatch):
                reverse(name, args=args)

    def test_active_classifications_are_available(self):
        for model in ('ProblemType', 'ProblemGroup', 'ExamTag', 'ExamTagProblemPoint', 'ContestTag'):
            with self.subTest(model=model):
                self.assertEqual(apps.get_model('judge', model).__name__, model)

        self.assertTrue(reverse('examtag_select2'))
        self.assertTrue(reverse('admin:judge_problemtype_changelist'))
        self.assertTrue(reverse('admin:judge_examtag_changelist'))
