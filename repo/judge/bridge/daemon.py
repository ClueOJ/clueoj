import logging
import signal
import threading
from functools import partial

from django.conf import settings
from django.db import connections

from judge.bridge import queue_timing, usage_spool
from judge.bridge.django_handler import DjangoHandler
from judge.bridge.judge_handler import JudgeHandler
from judge.bridge.judge_list import JudgeList
from judge.bridge.server import Server
from judge.models import Judge, Submission

logger = logging.getLogger('judge.bridge')


def reset_judges():
    Judge.objects.update(online=False, supports_remote_data=False, ping=None, load=None)


def judge_daemon():
    from judge.judgeapi import record_terminal_update
    reset_judges()
    # In-flight submissions may have been reset by a rejudge and never graded.
    for submission_id in Submission.objects.filter(status__in=Submission.IN_PROGRESS_GRADING_STATUS) \
            .values_list('id', flat=True):
        record_terminal_update(submission_id, status='IE', result='IE', error=None)
    # This thread waits for shutdown and won't use the ORM again.
    connections.close_all()
    judges = JudgeList()

    judge_server = Server(settings.BRIDGED_JUDGE_ADDRESS, partial(JudgeHandler, judges=judges),
                          max_connections=settings.BRIDGED_MAX_JUDGE_CONNECTIONS)
    django_server = Server(settings.BRIDGED_DJANGO_ADDRESS, partial(DjangoHandler, judges=judges))

    usage_spool.start()
    queue_timing.start()
    threading.Thread(target=django_server.serve_forever).start()
    threading.Thread(target=judge_server.serve_forever).start()

    stop = threading.Event()

    def signal_handler(signum, _):
        logger.info('Exiting due to %s', signal.Signals(signum).name)
        stop.set()

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGQUIT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    try:
        stop.wait()
    finally:
        django_server.shutdown()
        judge_server.shutdown()
        queue_timing.stop()
        usage_spool.stop()
