from functools import partial

from django.conf import settings
from django.contrib.auth.context_processors import PermWrapper
from django.contrib.sites.shortcuts import get_current_site
from django.core.cache import cache
from django.utils.functional import SimpleLazyObject, new_method_proxy

from judge import event_poster as event
from judge.caching import NAVIGATION_BAR_CACHE_KEY
from judge.utils.caniuse import CanIUse, SUPPORT
from judge.utils.tickets import report_issue_url
from .models import NavigationBar, Profile


class FixedSimpleLazyObject(SimpleLazyObject):
    if not hasattr(SimpleLazyObject, '__iter__'):
        __iter__ = new_method_proxy(iter)


def get_resource(request):
    use_https = settings.DMOJ_SSL
    if use_https == 1:
        scheme = 'https' if request.is_secure() else 'http'
    elif use_https > 1:
        scheme = 'https'
    else:
        scheme = 'http'
    return {
        'INLINE_JQUERY': settings.INLINE_JQUERY,
        'INLINE_FONTAWESOME': settings.INLINE_FONTAWESOME,
        'JQUERY_JS': settings.JQUERY_JS,
        'FONTAWESOME_CSS': settings.FONTAWESOME_CSS,
        'DMOJ_SCHEME': scheme,
        'DMOJ_CANONICAL': settings.DMOJ_CANONICAL,
        'DMOJ_SELECT2_THEME': settings.DMOJ_SELECT2_THEME,
    }


def get_profile(request):
    if request.user.is_authenticated:
        return Profile.objects.get_or_create(user=request.user)[0]
    return None


def comet_location(request):
    if request.is_secure():
        websocket = getattr(settings, 'EVENT_DAEMON_GET_SSL', settings.EVENT_DAEMON_GET)
        poll = getattr(settings, 'EVENT_DAEMON_POLL_SSL', settings.EVENT_DAEMON_POLL)
    else:
        websocket = settings.EVENT_DAEMON_GET
        poll = settings.EVENT_DAEMON_POLL
    return {'EVENT_DAEMON_LOCATION': websocket,
            'EVENT_DAEMON_POLL_LOCATION': poll,
            'EVENT_LAST_MSG': event.last()}


def navigation_bar_items():
    return cache.get_or_set(NAVIGATION_BAR_CACHE_KEY, lambda: list(NavigationBar.objects.all()), 3600)


def __nav_tab(path, nav_items):
    best_match = None
    best_score = None

    # Prefer explicit regex highlight rules from admin.
    for item in nav_items:
        match = item.pattern.search(path)
        if not match:
            continue
        score = (match.end() - match.start(), item.level, len(item.path or ''))
        if best_score is None or score > best_score:
            best_match = item
            best_score = score

    # Fallback for admin tabs: if regex is misconfigured, infer active tab from path.
    if best_match is None:
        for item in nav_items:
            target = (item.path or '').strip()
            if not target.startswith('/'):
                continue
            normalized = target.rstrip('/') or '/'
            if path != normalized and not path.startswith(normalized + '/'):
                continue
            score = (len(normalized), item.level)
            if best_score is None or score > best_score:
                best_match = item
                best_score = score

    if best_match is None:
        return []
    return [
        item.key for item in nav_items
        if item.tree_id == best_match.tree_id and item.lft <= best_match.lft and item.rght >= best_match.rght
    ]


def general_info(request):
    path = request.get_full_path()
    nav_bar = FixedSimpleLazyObject(navigation_bar_items)
    return {
        'nav_tab': FixedSimpleLazyObject(partial(__nav_tab, request.path, nav_bar)),
        'nav_bar': nav_bar,
        'LOGIN_RETURN_PATH': '' if path.startswith('/accounts/') else path,
        'report_issue_url': report_issue_url,
        'perms': PermWrapper(request.user),
        'HAS_WEBAUTHN': bool(settings.WEBAUTHN_RP_ID),
    }


def site(request):
    return {'site': get_current_site(request)}


def misc_config(request):
    return {'misc_config': request.misc_config}


def site_name(request):
    return {'SITE_NAME': settings.SITE_NAME,
            'SITE_LONG_NAME': settings.SITE_LONG_NAME,
            'SITE_ADMIN_EMAIL': settings.SITE_ADMIN_EMAIL}


def site_theme(request):
    # Middleware populating `profile` may not have loaded at this point if we're called from an error context.
    if hasattr(request.user, 'profile'):
        preferred_css = settings.DMOJ_THEME_CSS.get(request.profile.site_theme)
    else:
        preferred_css = None
    return {
        'DARK_STYLE_CSS': settings.DMOJ_THEME_CSS['dark'],
        'LIGHT_STYLE_CSS': settings.DMOJ_THEME_CSS['light'],
        'PREFERRED_STYLE_CSS': preferred_css,
    }


def math_setting(request):
    caniuse = CanIUse(request.META.get('HTTP_USER_AGENT', ''))

    # Middleware populating `profile` may not have loaded at this point if we're called from an error context.
    if hasattr(request.user, 'profile'):
        engine = request.profile.math_engine
    else:
        engine = settings.MATHOID_DEFAULT_TYPE
    if engine == 'auto':
        engine = 'mml' if bool(settings.MATHOID_URL) and caniuse.mathml == SUPPORT else 'jax'
    return {'MATH_ENGINE': engine, 'REQUIRE_JAX': engine == 'jax', 'caniuse': caniuse}
