import math
from uuid import uuid4

import pytz
from django.conf import settings
from django.utils import timezone

from judge.bridge import usage_spool
from judge.utils.problem_organization import problem_organization


class PendingJudgingUsage:
    """One acknowledged attempt. The duplicate grading-begin guard also protects testcase results."""

    @staticmethod
    def with_owner(queryset):
        if not usage_spool.ENABLED:
            return queryset
        return queryset.annotate(usage_owner=problem_organization('problem_id'))

    def __init__(self, ack):
        self.started = self.finished = False
        self.last_position = 0
        self.seconds = 0
        self.attempt_id = None
        if usage_spool.ENABLED:
            zone = pytz.timezone(getattr(settings, 'JUDGING_USAGE_TIME_ZONE', settings.DEFAULT_USER_TIME_ZONE))
            self.usage_date = timezone.localtime(timezone.now(), zone).date()
            self.organization_key = ack.usage_owner or 0
            self.is_rejudge = ack.rejudged_date is not None
            self.attempt_id = uuid4().hex

    def begin(self):
        if self.started or self.finished:
            return False
        self.started = True
        return True

    def record(self, cases):
        if not self.attempt_id or not self.started or self.finished:
            return
        # TCP preserves packet order. Ignore positions already counted in an earlier packet.
        for case in sorted(cases, key=lambda case: case['position']):
            if case['position'] > self.last_position:
                value = float(case['time'] or 0)
                if math.isfinite(value) and value >= 0:
                    self.seconds += value
                self.last_position = case['position']

    def finish(self):
        # Terminal and retry handlers call this after commit. Disconnect can finish a partial run.
        if self.finished:
            return
        self.finished = True
        if self.attempt_id:
            usage_spool.emit((self.attempt_id, self.usage_date.isoformat(), self.organization_key,
                              'rejudge' if self.is_rejudge else 'normal', round(self.seconds * 1000000)))
