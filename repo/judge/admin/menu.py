from wpadmin.menu.custom import CustomModelLeftMenuWithDashboard, SubModelMenu
from wpadmin.utils import get_admin_site

from judge.models import Profile


class UserSubMenu(SubModelMenu):
    def _get_admin_add_url(self, model, context):
        # WPAdmin normally reverses the add URL even for models that cannot be added.
        if model is Profile and not get_admin_site(context)._registry[model].has_add_permission(context['request']):
            return None
        return super()._get_admin_add_url(model, context)


class AdminMenu(CustomModelLeftMenuWithDashboard):
    def get_model_children(self, context):
        items = super().get_model_children(context)
        return [
            UserSubMenu(**vars(item)) if isinstance(item, SubModelMenu) and 'judge.Profile' in item.subtree else item
            for item in items
        ]
