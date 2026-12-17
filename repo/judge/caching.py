from django.core.cache import cache


def user_completed_cache_key(user_id):
    return 'user_complete:v2:%d' % user_id


def finished_submission(sub):
    keys = [user_completed_cache_key(sub.user_id), 'user_attempted:%s' % sub.user_id]
    if hasattr(sub, 'contest'):
        participation = sub.contest.participation
        keys += ['contest_complete:%d' % participation.id]
        keys += ['contest_attempted:%d' % participation.id]
    cache.delete_many(keys)
