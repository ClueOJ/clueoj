import hmac
import json
import logging
import threading
import time
import uuid
from collections import deque, namedtuple
from operator import itemgetter

from django import db
from django.conf import settings
from django.core import signing
from django.core.exceptions import ValidationError
from django.utils import timezone

from judge import event_poster as event
from judge.bridge import queue_timing
from judge.bridge.base_handler import ZlibPacketHandler, proxy_list
from judge.bridge.judge_list import DeferredSubmission, InvalidSubmission, retry_in_thread
from judge.bridge.selection import JudgeSelection, ensure_connection as _ensure_connection
from judge.caching import finished_submission
from judge.judgeapi import record_terminal_update
from judge.models import Judge, Language, LanguageLimit, Problem, Profile, \
    RuntimeVersion, Submission, SubmissionTestCase
from judge.utils.batch_scoring import finalize_batch_results, scaled_score, scoring_snapshot
from judge.utils.judging_usage import PendingJudgingUsage
from judge.utils.manual_subtasks import validate_manual_files
from judge.utils.remote_data import CAPABILITY, TICKET_SALT, remote_ready
from judge.utils.url import get_absolute_submission_file_url

logger = logging.getLogger('judge.bridge')
json_log = logging.getLogger('judge.json.bridge')

UPDATE_RATE_LIMIT = 5
UPDATE_RATE_TIME = 0.5
SubmissionData = namedtuple(
    'SubmissionData',
    'time memory short_circuit pretests_only contest_no attempt_no user_id file_only file_size_limit '
    'batch_scoring data_lock invocation',
    defaults=(False,),
)


class JudgeHandler(ZlibPacketHandler):
    proxies = proxy_list(settings.BRIDGED_JUDGE_PROXIES or [])

    def __init__(self, request, client_address, server, judges):
        super().__init__(request, client_address, server)

        self.judges = judges
        self.handlers = {
            'grading-begin': self.on_grading_begin,
            'grading-end': self.on_grading_end,
            'compile-error': self.on_compile_error,
            'compile-message': self.on_compile_message,
            'batch-begin': self.on_batch_begin,
            'batch-end': self.on_batch_end,
            'test-case-status': self.on_test_case,
            'internal-error': self.on_internal_error,
            'submission-terminated': self.on_submission_terminated,
            'submission-acknowledged': self.on_submission_acknowledged,
            'problem-data-prepared': self.on_problem_data_prepared,
            'problem-data-unavailable': self.on_problem_data_unavailable,
            'ping-response': self.on_ping_response,
            'supported-problems': self.on_supported_problems,
            'handshake': self.on_handshake,
        }
        self._working = False
        self._no_response_job = None
        self._problems = []
        self.executors = {}
        self.problems = {}
        self.latency = None
        self.time_delta = None
        self.load = 1e100
        self.name = None
        self.is_disabled = False
        self.manual_only = False
        self.batch_id = None
        self.in_batch = False
        self._stop_ping = threading.Event()
        self._ping_average = deque(maxlen=6)  # 1 minute average, just like load
        self._time_delta = deque(maxlen=6)

        # each value is (updates, last reset)
        self.update_counter = {}
        self.judge = None
        self.judge_address = None

        self._submission_cache_id = None
        self._submission_cache = {}
        self._dispatch_id = None
        self._timing = None
        self.capabilities = set()
        self._remote_run = None
        self._remote_preparing = False
        self._remote_retry_after = 0

    def on_connect(self):
        self.timeout = 15
        logger.info('Judge connected from: %s', self.client_address)
        json_log.info(self._make_json_log(action='connect'))

    def on_disconnect(self):
        self._stop_ping.set()
        if self._no_response_job:
            self._no_response_job.cancel()
            self._no_response_job = None

        # Keep a usable session so the disconnect can finish even when the DB is at capacity.
        connection = db.connections['default']
        if (connection.connection is not None and not connection.in_atomic_block
                and not connection.is_usable()):
            connection.close()

        if self._working:
            logger.error('Judge %s disconnected while handling submission %s', self.name, self._working)
        if getattr(self, '_remote_preparing', False):
            self._retry_remote_submission(disconnected=True)
        if self._working:
            self._finish_usage()
        self.judges.remove(self)
        if self.name is not None:
            self._disconnected()
        logger.info('Judge disconnected from: %s with name %s', self.client_address, self.name)

        json_log.info(self._make_json_log(action='disconnect', info='judge disconnected'))
        if self._working:
            from judge.utils.test_data_lock import locked_problem
            problem_id = Submission.objects.filter(pk=self._working).values_list('problem_id', flat=True).first()
            if problem_id is not None:
                with locked_problem(problem_id):
                    if self._current_score_run({'submission-id': self._working}):
                        record_terminal_update(self._working, status='IE', result='IE', error='')
                        submission_id = self._working
                        db.transaction.on_commit(lambda: self._refresh_cumulative_profile(submission_id))

    def _authenticate(self, id, key):
        try:
            judge = Judge.objects.get(name=id)
        except Judge.DoesNotExist:
            return False

        if not hmac.compare_digest(judge.auth_key, key):
            logger.warning('Judge authentication failure: %s', self.client_address)
            json_log.warning(self._make_json_log(action='auth', judge=id, info='judge failed authentication'))
            return False

        if judge.is_blocked:
            json_log.warning(self._make_json_log(action='auth', judge=id, info='judge authenticated but is blocked'))
            return False

        # Use the same spelling as the ban lists even on case-insensitive databases.
        self.name = judge.name
        # register() can drain the queue before _connected() runs.
        self.is_disabled = judge.is_disabled
        self.manual_only = judge.manual_only
        return True

    @db.transaction.atomic
    def _connected(self):
        judge = self.judge = Judge.objects.select_for_update().get(name=self.name)
        judge.start_time = timezone.now()
        judge.online = True
        judge.supports_remote_data = CAPABILITY in self.capabilities
        judge.problems.set(Problem.objects.filter(code__in=list(self.problems.keys())))
        judge.runtimes.set(Language.objects.filter(key__in=list(self.executors.keys())))

        # Delete now in case we somehow crashed and left some over from the last connection
        RuntimeVersion.objects.filter(judge=judge).delete()
        versions = []
        for lang in judge.runtimes.all():
            versions += [
                RuntimeVersion(language=lang, name=name, version='.'.join(map(str, version)), priority=idx, judge=judge)
                for idx, (name, version) in enumerate(self.executors[lang.key])
            ]
        RuntimeVersion.objects.bulk_create(versions)
        judge.last_ip = self.client_address[0]
        judge.save(update_fields=['start_time', 'online', 'last_ip', 'supports_remote_data'])
        self.judge_address = '[%s]:%s' % (self.client_address[0], self.client_address[1])
        json_log.info(self._make_json_log(action='auth', info='judge successfully authenticated',
                                          executors=list(self.executors.keys())))

    @db.transaction.atomic
    def _disconnected(self):
        connection = Judge.objects.filter(id=self.judge.id, start_time=self.judge.start_time)
        if connection.update(online=False, supports_remote_data=False):
            RuntimeVersion.objects.filter(judge=self.judge).delete()

    def _update_ping(self):
        try:
            Judge.objects.filter(name=self.name).update(ping=self.latency, load=self.load)
        except db.DatabaseError:
            logger.warning('Could not update ping for judge %s', self.name, exc_info=True)
            if not db.connection.in_atomic_block:
                db.connection.close()

    def send(self, data):
        super().send(json.dumps(data, separators=(',', ':')))

    def on_handshake(self, packet):
        if 'id' not in packet or 'key' not in packet:
            logger.warning('Malformed handshake: %s', self.client_address)
            self.close()
            return

        if not self._authenticate(packet['id'], packet['key']):
            self.close()
            return

        self.timeout = 60
        self._problems = packet['problems']
        self.problems = dict(self._problems)
        self.executors = packet['executors']
        self.capabilities = set(packet.get('capabilities', []))

        self.send({'name': 'handshake-success'})
        logger.info('Judge authenticated: %s (%s)', self.client_address, packet['id'])
        self.judges.register(self)
        threading.Thread(target=self._ping_thread).start()
        self._connected()

    def _can_judge_problem(self, problem, submission_id, selection):
        if selection.is_remote(self.name):
            return (CAPABILITY in getattr(self, 'capabilities', ()) and
                    time.monotonic() >= getattr(self, '_remote_retry_after', 0) and
                    selection.data_for(problem, submission_id).remote)
        return (not getattr(settings, 'REMOTE_JUDGING_ENABLED', False) or
                selection.data_for(problem, submission_id).local)

    def can_judge(self, problem, executor, judge_id=None, submission_id=None, *, selection=None):
        if executor not in self.executors:
            return False
        if self.is_disabled or (judge_id and self.name != judge_id) or (self.manual_only and not judge_id):
            return False
        selection = selection or JudgeSelection((self,))
        if problem not in self.problems and (CAPABILITY not in getattr(self, 'capabilities', ()) or
                                             not selection.is_remote(self.name)):
            return False
        return self._can_judge_problem(problem, submission_id, selection)

    @property
    def working(self):
        return bool(self._working)

    def _current_score_run(self, packet):
        row = Submission.objects.filter(pk=packet['submission-id']).values('status', 'batch_scoring').first()
        if row is None or row['status'] not in Submission.IN_PROGRESS_GRADING_STATUS:
            return False
        token = (row['batch_scoring'] or {}).get('dispatch_id')
        if packet.get('dispatch-id') and packet['dispatch-id'] != token:
            return False
        if not token:  # Legacy runs still need an active DB status.
            return True
        return (getattr(self, '_working', None) == packet['submission-id'] and
                getattr(self, '_dispatch_id', None) == token)

    def get_related_submission_data(self, submission):
        _ensure_connection()

        try:
            pid, time, memory, short_circuit, lid, is_pretested, sub_date, uid, part_virtual, part_id, \
                file_only, file_size_limit = (
                    Submission.objects.filter(id=submission)
                              .values_list('problem__id', 'problem__time_limit', 'problem__memory_limit',
                                           'problem__short_circuit', 'language__id', 'is_pretested', 'date',
                                           'user__id', 'contest__participation__virtual', 'contest__participation__id',
                                           'language__file_only', 'language__file_size_limit')).get()
        except Submission.DoesNotExist:
            logger.error('Submission vanished: %s', submission)
            json_log.error(self._make_json_log(
                sub=submission, action='request',
                info='submission vanished when fetching info',
            ))
            raise InvalidSubmission(submission)

        attempt_no = Submission.objects.filter(problem__id=pid, contest__participation__id=part_id, user__id=uid,
                                               date__lt=sub_date).exclude(status__in=('CE', 'IE')).count() + 1

        try:
            time, memory = (LanguageLimit.objects.filter(problem__id=pid, language__id=lid)
                            .values_list('time_limit', 'memory_limit').get())
        except LanguageLimit.DoesNotExist:
            pass

        # Share this run's scoring policy through optional metadata understood by newer judges.
        problem = Problem.objects.select_related('mirror_root').get(pk=pid)
        try:
            validate_manual_files(problem)
        except ValidationError as exc:
            self._fail_scoring_result(submission, ' '.join(exc.messages))
            raise InvalidSubmission(submission) from exc
        from judge.utils.problem_data import problem_data_lock_path, problem_data_lock_key_for_problem
        data_lock = problem_data_lock_key_for_problem(problem)
        # Create a readable lock file before the judge opens its shared read lock.
        with open(problem_data_lock_path(data_lock), 'a'):
            pass
        snapshot = scoring_snapshot(problem)
        previous = Submission.objects.values_list('batch_scoring', flat=True).get(pk=submission) or {}
        from judge.models import ProblemInvocationItem
        invocation = ProblemInvocationItem.objects.filter(submission_id=submission).exists()
        if invocation:
            short_circuit = False
            is_pretested = False
        self._dispatch_id = previous.get('dispatch_id')
        snapshot['dispatch_id'] = self._dispatch_id
        snapshot['streak'] = previous.get('streak', {})
        from judge.models import ProblemDataManifest
        digest = (ProblemDataManifest.objects.filter(problem_id=problem.mirror_of_id or problem.pk)
                  .exclude(sha256='').values_list('sha256', flat=True).first())
        if digest:
            snapshot['data_manifest_sha256'] = digest
        Submission.objects.filter(pk=submission).update(batch_scoring=snapshot)

        return SubmissionData(
            time=time,
            memory=memory,
            short_circuit=short_circuit,
            pretests_only=is_pretested,
            contest_no=part_virtual,
            attempt_no=attempt_no,
            user_id=uid,
            file_only=file_only,
            file_size_limit=file_size_limit,
            batch_scoring={key: snapshot[key] for key in ('version', 'default', 'full', 'pretests', 'overrides')},
            data_lock=data_lock,
            invocation=invocation,
        )

    def disconnect(self, force=False):
        if force:
            # Yank the power out.
            self.close()
        else:
            self.send({'name': 'disconnect'})

    def submit(self, id, problem, language, source):
        assigned = time.monotonic()
        from judge.utils.test_data_lock import locked_problem, require_judging_allowed
        row = Submission.objects.filter(pk=id).values('problem_id', 'status', 'batch_scoring').first()
        if row is None:
            raise InvalidSubmission(id)
        invalid_submission = None
        with locked_problem(row['problem_id']) as current_problem:
            current = Submission.objects.filter(pk=id).values('status', 'batch_scoring', 'date', 'rejudged_date').get()
            expected = self.judges.dispatch_ids.get(id)
            if (current['status'] not in Submission.IN_PROGRESS_GRADING_STATUS or
                    (expected and expected != (current['batch_scoring'] or {}).get('dispatch_id'))):
                raise InvalidSubmission(id)
            try:
                require_judging_allowed(row['problem_id'])
            except ValidationError as exc:
                raise InvalidSubmission(id) from exc
            root = current_problem.mirror_of if current_problem.mirror_of_id else current_problem
            if problem != root.code:
                # A queued request must never read a different dataset from
                # the one protected by its file-lock metadata.
                raise InvalidSubmission(id)
            # Availability can change after selection. Read it again under the data lock.
            if not self._can_judge_problem(root.code, id, JudgeSelection((self,))):
                raise DeferredSubmission(id)
            self._timing = queue_timing.initial(current, self.name, getattr(self.judges, 'arrivals', {}).get(id),
                                                assigned)
            try:
                self._submit(id, root.code, language, source)
            except InvalidSubmission as exc:
                # Manual-file validation records IE before refusing dispatch.
                # Commit that terminal state instead of rolling it back to QU.
                invalid_submission = exc
        if invalid_submission is not None:
            raise invalid_submission

    def _submit(self, id, problem, language, source):
        data = self.get_related_submission_data(id)
        self._remote_run = None
        self._remote_preparing = False
        remote = Judge.objects.filter(name=self.name, is_remote=True).first()
        remote_meta = None
        if remote:
            root = Problem.objects.get(code=problem)
            publication = remote_ready(root)
            if publication is None or not self._dispatch_id:
                raise DeferredSubmission(id)
            self._remote_run = {'root': root.pk, 'sha256': publication.sha256}
            self._remote_preparing = True
            # get_related_submission_data persisted the full run snapshot. Its
            # returned policy is filtered for the client and must not overwrite
            # dispatch_id, streak or cumulative-scoring metadata in the DB.
            Submission.objects.filter(pk=id).update(judged_on=remote)
            remote_meta = {
                'sha256': publication.sha256, 'root': root.pk, 'url': settings.REMOTE_JUDGE_DATA_URL,
                'ticket': signing.dumps({'submission': id, 'dispatch': self._dispatch_id, 'judge': remote.pk,
                                         'root': root.pk, 'manifest': publication.sha256}, salt=TICKET_SALT),
            }
        self._working = id
        self._pending_usage = None
        no_response_job = threading.Timer(20, self._kill_if_no_response, args=(id,))
        no_response_job.daemon = True
        self._no_response_job = no_response_job
        no_response_job.start()
        try:
            packet = {
                'name': 'submission-request',
                'submission-id': id,
                'problem-id': problem,
                'language': language,
                'source': source if not data.file_only else get_absolute_submission_file_url(source),
                'time-limit': data.time,
                'memory-limit': data.memory,
                'short-circuit': data.short_circuit,
                'meta': {
                    'pretests-only': data.pretests_only,
                    'in-contest': data.contest_no,
                    'attempt-no': data.attempt_no,
                    'user': data.user_id,
                    'file-only': data.file_only,
                    'file-size-limit': data.file_size_limit,
                    'batch-scoring': data.batch_scoring,
                },
            }
            if getattr(data, 'data_lock', None):
                packet['meta']['problem-data-lock'] = data.data_lock
            if getattr(data, 'invocation', False):
                packet['meta']['invocation'] = True
            if getattr(self, '_dispatch_id', None):
                packet['meta']['dispatch-id'] = self._dispatch_id
            if remote_meta is not None:
                packet['meta']['remote-data'] = remote_meta
            self.send(packet)
        except Exception:
            no_response_job.cancel()
            if self._no_response_job is no_response_job:
                self._no_response_job = None
            self._working = False
            self._remote_preparing = False
            self._remote_run = None
            raise

    def _kill_if_no_response(self, submission):
        if self._working != submission:
            return
        self._no_response_job = None
        logger.error('Judge failed to acknowledge submission: %s: %s', self.name, submission)
        self.close()

    def on_timeout(self):
        if self.name:
            logger.warning('Judge seems dead: %s: %s', self.name, self._working)

    def on_submission_processing(self, packet, ack):
        id = packet['submission-id']
        if getattr(self, '_pending_usage', None) is not None:
            return
        if Submission.objects.filter(id=id).update(status='P', judged_on=self.judge):
            usage = PendingJudgingUsage(ack)
            db.transaction.on_commit(lambda: setattr(self, '_pending_usage', usage))
            event.post('sub_%s' % Submission.get_id_secret(id), {'type': 'processing'})
            self._post_update_submission(id, 'processing')
            json_log.info(self._make_json_log(packet, action='processing'))
        else:
            logger.warning('Unknown submission: %s', id)
            json_log.error(self._make_json_log(packet, action='processing', info='unknown submission'))

    def on_submission_wrong_acknowledge(self, packet, expected, got):
        json_log.error(self._make_json_log(packet, action='processing', info='wrong-acknowledge', expected=expected))
        record_terminal_update(expected, status='IE', result='IE', error=None)
        record_terminal_update(got, queryset=Submission.objects.filter(status='QU'),
                               status='IE', result='IE', error=None)

    def on_submission_acknowledged(self, packet, ack=None):
        if self._working and not self._current_score_run({'submission-id': self._working}):
            return
        if not packet.get('submission-id', None) == self._working:
            logger.error('Wrong acknowledgement: %s: %s, expected: %s', self.name, packet.get('submission-id', None),
                         self._working)
            self.on_submission_wrong_acknowledge(packet, self._working, packet.get('submission-id', None))
            self.close()
            return
        logger.info('Submission acknowledged: %d', self._working)
        if self._no_response_job:
            self._no_response_job.cancel()
            self._no_response_job = None
        self.on_submission_processing(packet, ack)

    def on_problem_data_prepared(self, packet):
        run = getattr(self, '_remote_run', None)
        if run and packet.get('sha256') == run['sha256']:
            self._remote_preparing = False

    def on_problem_data_unavailable(self, packet):
        run = getattr(self, '_remote_run', None)
        if run and packet.get('sha256') == run['sha256']:
            self._retry_remote_submission()

    def _retry_remote_submission(self, disconnected=False):
        if not getattr(self, '_remote_preparing', False) or not getattr(self, '_retry_request', None):
            return False
        from judge.utils.test_data_lock import locked_problem
        submission_id = self._working
        problem_id = Submission.objects.filter(pk=submission_id).values_list('problem_id', flat=True).first()
        if problem_id is None:
            return False
        with locked_problem(problem_id):
            row = Submission.objects.select_for_update().get(pk=submission_id)
            if (row.status not in ('QU', 'P') or
                    (row.batch_scoring or {}).get('dispatch_id') != self._dispatch_id):
                return False
            run = dict(row.batch_scoring or {})
            token = run['dispatch_id'] = str(uuid.uuid4())
            Submission.objects.filter(pk=submission_id).update(status='QU', judged_on=None, batch_scoring=run)
            self._remote_retry_after = time.monotonic() + settings.REMOTE_DATA_RETRY_SECONDS

            def retry():
                self._finish_usage()
                if disconnected:
                    with self.judges.lock:
                        self.judges.judges.discard(self)
                self.judges.defer(self, submission_id, token)
                if not disconnected:
                    timer = threading.Timer(settings.REMOTE_DATA_RETRY_SECONDS, retry_in_thread, args=(self.judges,))
                    timer.daemon = True
                    timer.start()

            db.transaction.on_commit(retry)
        logger.warning('Requeued submission %s after remote data preparation failed on %s', submission_id, self.name)
        return True

    def abort(self):
        self.send({'name': 'terminate-submission', 'submission-id': self._working,
                   'dispatch-id': self._dispatch_id})

    def get_current_submission(self):
        return self._working or None

    def ping(self):
        self.send({'name': 'ping', 'when': time.time()})

    def on_packet(self, data):
        try:
            try:
                data = json.loads(data)
                if 'name' not in data:
                    raise ValueError
            except ValueError:
                self.on_malformed(data)
            else:
                handler = self.handlers.get(data['name'], self.on_malformed)
                self._handle_submission_packet(handler, data)
        except Exception:
            logger.exception('Error in packet handling (Judge-side): %s', self.name)
            self._packet_exception()
            # You can't crash here because you aren't so sure about the judges
            # not being malicious or simply malformed. THIS IS A SERVER!

    def _handle_submission_packet(self, handler, packet):
        submission_id = packet.get('submission-id')
        if submission_id is None:
            handler(packet)
            return
        from judge.utils.test_data_lock import locked_problem
        terminal = packet['name'] in ('grading-end', 'compile-error', 'internal-error', 'submission-terminated',
                                      'problem-data-unavailable')
        timed = packet['name'] == 'grading-begin' or (terminal and packet['name'] != 'problem-data-unavailable')
        arrival = time.monotonic() if timed else None
        if getattr(self, '_remote_run', None) and packet.get('dispatch-id') != self._dispatch_id:
            return
        problem_id = Submission.objects.filter(pk=submission_id).values_list('problem_id', flat=True).first()
        if problem_id is None:
            return
        with locked_problem(problem_id):
            self._packet_transaction = True
            try:
                # Serialize the actual writes with Unlock, including testcase bulk writes.
                locked = Submission.objects.select_for_update()
                is_ack = packet['name'] == 'submission-acknowledged'
                if is_ack:
                    locked = PendingJudgingUsage.with_owner(locked)
                row = locked.get(pk=submission_id)
                if self._current_score_run(packet):
                    if is_ack:
                        # Reuse the locked row. Only ACK needs the current problem owner.
                        handler(packet, row)
                        return
                    timing = getattr(self, '_timing', None)
                    if timed and timing is not None and self._working == submission_id:
                        # Capture this run before release can assign a new one. A rollback discards the hook.
                        callback = timing.complete if terminal else timing.started
                        db.transaction.on_commit(lambda: callback(arrival))
                    handler(packet)
                elif (terminal and self._working == submission_id and
                      (not packet.get('dispatch-id') or packet['dispatch-id'] == self._dispatch_id)):
                    self._free_self(packet, 'AB')
                elif packet['name'] == 'submission-acknowledged' and self._working == submission_id:
                    if self._no_response_job:
                        self._no_response_job.cancel()
                        self._no_response_job = None
                    db.transaction.on_commit(self.abort)

            finally:
                self._packet_transaction = False

    def _packet_exception(self):
        json_log.exception(self._make_json_log(sub=self._working, info='packet processing exception'))

    def _submission_is_batch(self, id):
        if not Submission.objects.filter(id=id).update(batch=True):
            logger.warning('Unknown submission: %s', id)

    def on_supported_problems(self, packet):
        logger.info('%s: Updated problem list', self.name)
        self._problems = packet['problems']
        self.problems = dict(self._problems)
        if not self.working:
            self.judges.update_problems(self)

        self.judge.problems.set(Problem.objects.filter(code__in=list(self.problems.keys())))
        json_log.info(self._make_json_log(action='update-problems', count=len(self.problems)))

    def on_grading_begin(self, packet):
        if not self._current_score_run(packet):
            return
        logger.info('%s: Grading has begun on: %s', self.name, packet['submission-id'])
        if packet['submission-id'] != self._working:
            return
        usage = self._pending_usage
        if usage is not None and (usage.started or usage.finished):
            return
        self.batch_id = None

        if Submission.objects.filter(id=packet['submission-id']).update(
                status='G', is_pretested=packet['pretested'], current_testcase=1,
                batch=False, judged_date=timezone.now()):
            if usage is not None:
                db.transaction.on_commit(usage.begin)
            SubmissionTestCase.objects.filter(submission_id=packet['submission-id']).delete()
            Submission.objects.get(pk=packet['submission-id']).batch_results.all().delete()
            event.post('sub_%s' % Submission.get_id_secret(packet['submission-id']), {'type': 'grading-begin'})
            self._post_update_submission(packet['submission-id'], 'grading-begin')
            json_log.info(self._make_json_log(packet, action='grading-begin'))
        else:
            logger.warning('Unknown submission: %s', packet['submission-id'])
            json_log.error(self._make_json_log(packet, action='grading-begin', info='unknown submission'))

    def on_grading_end(self, packet):
        if not self._current_score_run(packet):
            return
        dispatch_id = getattr(self, '_dispatch_id', None)
        logger.info('%s: Grading has ended on: %s', self.name, packet['submission-id'])
        self._free_self(packet, 'D')
        self.batch_id = None

        try:
            submission = Submission.objects.get(id=packet['submission-id'])
        except Submission.DoesNotExist:
            logger.warning('Unknown submission: %s', packet['submission-id'])
            json_log.error(self._make_json_log(packet, action='grading-end', info='unknown submission'))
            return

        try:
            with db.transaction.atomic():
                # Same lock order as dispatch/rebuild. Check the token again
                # under the lock so a stale callback cannot finish a new run.
                problem = Problem.objects.select_for_update().get(pk=submission.problem_id)
                # Lock only this submission; an exclusive joined Profile lock
                # conflicts with offline publication's shared FK checks.
                submission = Submission.objects.select_for_update().get(pk=submission.pk)
                submission.problem = problem
                if (submission.batch_scoring or {}).get('dispatch_id') != dispatch_id:
                    return
                time = 0
                memory = 0
                status = 0
                status_codes = ['SC', 'AC', 'WA', 'MLE', 'TLE', 'IR', 'RTE', 'OLE']
                cases = list(SubmissionTestCase.objects.filter(submission=submission).order_by('case'))
                # A request dispatched immediately before deployment may have no snapshot.
                if submission.batch_scoring is None:
                    submission.batch_scoring = scoring_snapshot(submission.problem)
                validate_manual_files(submission.problem)
                points, total = finalize_batch_results(submission, cases)
                for case in cases:
                    time += case.time or 0
                    memory = max(memory, case.memory or 0)
                    status = max(status, status_codes.index(case.status))

                submission.case_points = points
                submission.case_total = total

                problem = submission.problem
                sub_points = scaled_score(points, total, problem.points, problem.partial)

                submission.status = 'D'
                submission.time = time
                submission.memory = memory
                submission.points = sub_points
                submission.result = status_codes[status]
                from judge.utils.streaks import consume_best_snapshot, record_completion
                streak_snapshot = consume_best_snapshot(submission)
                # Admission and publication fields belong to their lifecycle.
                submission.save(update_fields=['case_points', 'case_total', 'status', 'time',
                                               'memory', 'points', 'result', 'batch_scoring'])
                record_completion(submission, snapshot=streak_snapshot)

        except (ValueError, ValidationError) as exc:
            message = ' '.join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
            self._fail_scoring_result(submission.id, message)
            json_log.error(self._make_json_log(packet, action='grading-end', message=str(exc),
                                               finish=True, result='IE'))
            return

        json_log.info(self._make_json_log(
            packet, action='grading-end', time=time, memory=memory,
            points=sub_points, total=problem.points, result=submission.result,
            case_points=points, case_total=total, user=submission.user_id,
            problem=problem.code, finish=True,
        ))

        self._update_scoring_stats(submission)
        finished_submission(submission)

        event.post('sub_%s' % submission.id_secret, {
            'type': 'grading-end',
            'time': time,
            'memory': memory,
            'points': float(points),
            'total': float(problem.points),
            'result': submission.result,
        })
        if hasattr(submission, 'contest'):
            participation = submission.contest.participation
            event.post('contest_%d' % participation.contest_id, {'type': 'update'})
        self._post_update_submission(submission.id, 'grading-end', done=True)

    def _fail_scoring_result(self, submission_id, message):
        with db.transaction.atomic():
            submission = Submission.objects.get(pk=submission_id)
            submission.batch_results.all().delete()
            submission.status = submission.result = 'IE'
            submission.error = message
            submission.points = submission.case_points = submission.case_total = 0
            submission.save()
        self._update_scoring_stats(submission)
        finished_submission(submission)
        event.post('sub_%s' % submission.id_secret, {'type': 'internal-error'})
        if hasattr(submission, 'contest'):
            event.post('contest_%d' % submission.contest.participation.contest_id, {'type': 'update'})
        self._post_update_submission(submission.id, 'grading-end', done=True)

    def _update_scoring_stats(self, submission):
        if getattr(self, '_packet_transaction', False):
            db.transaction.on_commit(lambda: self._update_scoring_stats(submission))
            return
        from judge.judgeapi import update_submission_stats
        update_submission_stats(submission)

    def _refresh_cumulative_profile(self, submission_id):
        if getattr(self, '_packet_transaction', False):
            db.transaction.on_commit(lambda: self._refresh_cumulative_profile(submission_id))
            return
        submission = Submission.objects.select_related('problem', 'user').filter(pk=submission_id).first()
        if submission and submission.problem.subtask_score_state == 'ON':
            submission.user._updating_stats_only = True
            submission.user.calculate_points()

    def on_compile_error(self, packet):
        if not self._current_score_run(packet):
            return
        logger.info('%s: Submission failed to compile: %s', self.name, packet['submission-id'])
        self._free_self(packet, 'CE')

        if record_terminal_update(packet['submission-id'], status='CE', result='CE', error=packet['log']):
            submission = Submission.objects.select_related('problem', 'user').get(pk=packet['submission-id'])
            if submission.problem.subtask_score_state == 'ON':
                self._update_scoring_stats(submission)
            event.post('sub_%s' % Submission.get_id_secret(packet['submission-id']), {
                'type': 'compile-error',
                'log': packet['log'],
            })
            self._post_update_submission(packet['submission-id'], 'compile-error', done=True)
            json_log.info(self._make_json_log(packet, action='compile-error', log=packet['log'],
                                              finish=True, result='CE'))
        else:
            logger.warning('Unknown submission: %s', packet['submission-id'])
            json_log.error(self._make_json_log(packet, action='compile-error', info='unknown submission',
                                               log=packet['log'], finish=True, result='CE'))

    def on_compile_message(self, packet):
        if not self._current_score_run(packet):
            return
        logger.info('%s: Submission generated compiler messages: %s', self.name, packet['submission-id'])

        if Submission.objects.filter(id=packet['submission-id']).update(error=packet['log']):
            event.post('sub_%s' % Submission.get_id_secret(packet['submission-id']), {'type': 'compile-message'})
            json_log.info(self._make_json_log(packet, action='compile-message', log=packet['log']))
        else:
            logger.warning('Unknown submission: %s', packet['submission-id'])
            json_log.error(self._make_json_log(packet, action='compile-message', info='unknown submission',
                                               log=packet['log']))

    def on_internal_error(self, packet):
        if not self._current_score_run(packet):
            return
        try:
            raise ValueError('\n\n' + packet['message'])
        except ValueError:
            logger.exception('Judge %s failed while handling submission %s', self.name, packet['submission-id'])
        self._free_self(packet, 'IE')

        id = packet['submission-id']
        if record_terminal_update(id, status='IE', result='IE', error=packet['message']):
            self._refresh_cumulative_profile(id)
            event.post('sub_%s' % Submission.get_id_secret(id), {'type': 'internal-error'})
            self._post_update_submission(id, 'internal-error', done=True)
            json_log.info(self._make_json_log(packet, action='internal-error', message=packet['message'],
                                              finish=True, result='IE'))
        else:
            logger.warning('Unknown submission: %s', id)
            json_log.error(self._make_json_log(packet, action='internal-error', info='unknown submission',
                                               message=packet['message'], finish=True, result='IE'))

    def on_submission_terminated(self, packet):
        if not self._current_score_run(packet):
            return
        logger.info('%s: Submission aborted: %s', self.name, packet['submission-id'])
        self._free_self(packet, 'AB')

        if record_terminal_update(packet['submission-id'], status='AB', result='AB', points=0):
            self._refresh_cumulative_profile(packet['submission-id'])
            event.post('sub_%s' % Submission.get_id_secret(packet['submission-id']), {'type': 'aborted-submission'})
            self._post_update_submission(packet['submission-id'], 'terminated', done=True)
            json_log.info(self._make_json_log(packet, action='aborted', finish=True, result='AB'))
        else:
            logger.warning('Unknown submission: %s', packet['submission-id'])
            json_log.error(self._make_json_log(packet, action='aborted', info='unknown submission',
                                               finish=True, result='AB'))

    def on_batch_begin(self, packet):
        if not self._current_score_run(packet):
            return
        logger.info('%s: Batch began on: %s', self.name, packet['submission-id'])
        self.in_batch = True
        if self.batch_id is None:
            self.batch_id = 0
            self._submission_is_batch(packet['submission-id'])
        self.batch_id += 1

        json_log.info(self._make_json_log(packet, action='batch-begin', batch=self.batch_id))

    def on_batch_end(self, packet):
        if not self._current_score_run(packet):
            return
        self.in_batch = False
        logger.info('%s: Batch ended on: %s', self.name, packet['submission-id'])
        json_log.info(self._make_json_log(packet, action='batch-end', batch=self.batch_id))

    def on_test_case(self, packet, max_feedback=SubmissionTestCase._meta.get_field('feedback').max_length):
        if not self._current_score_run(packet):
            return
        logger.info('%s: %d test case(s) completed on: %s', self.name, len(packet['cases']), packet['submission-id'])

        id = packet['submission-id']
        if id != self._working:
            return
        updates = packet['cases']
        if not updates:
            return
        max_position = max(map(itemgetter('position'), updates))

        if not Submission.objects.filter(id=id).update(current_testcase=max_position + 1):
            logger.warning('Unknown submission: %s', id)
            json_log.error(self._make_json_log(packet, action='test-case', info='unknown submission'))
            return

        bulk_test_case_updates = []
        for result in updates:
            test_case = SubmissionTestCase(submission_id=id, case=result['position'])
            status = result['status']
            if status & 4:
                test_case.status = 'TLE'
            elif status & 8:
                test_case.status = 'MLE'
            elif status & 64:
                test_case.status = 'OLE'
            elif status & 2:
                test_case.status = 'RTE'
            elif status & 16:
                test_case.status = 'IR'
            elif status & 1:
                test_case.status = 'WA'
            elif status & 32:
                test_case.status = 'SC'
            else:
                test_case.status = 'AC'
            test_case.time = result['time']
            test_case.memory = result['memory']
            test_case.points = result['points']
            test_case.total = result['total-points']
            test_case.batch = self.batch_id if self.in_batch else None
            test_case.feedback = (result.get('feedback') or '')[:max_feedback]
            test_case.extended_feedback = result.get('extended-feedback') or ''
            test_case.output = result['output']
            bulk_test_case_updates.append(test_case)

            json_log.info(self._make_json_log(
                packet, action='test-case', case=test_case.case, batch=test_case.batch,
                time=test_case.time, memory=test_case.memory, feedback=test_case.feedback,
                extended_feedback=test_case.extended_feedback, output=test_case.output,
                points=test_case.points, total=test_case.total, status=test_case.status,
                voluntary_context_switches=result.get('voluntary-context-switches', 0),
                involuntary_context_switches=result.get('involuntary-context-switches', 0),
                runtime_version=result.get('runtime-version', ''),
            ))

        do_post = True

        if id in self.update_counter:
            cnt, reset = self.update_counter[id]
            cnt += 1
            if time.monotonic() - reset > UPDATE_RATE_TIME:
                del self.update_counter[id]
            else:
                self.update_counter[id] = (cnt, reset)
                if cnt > UPDATE_RATE_LIMIT:
                    do_post = False
        if id not in self.update_counter:
            self.update_counter[id] = (1, time.monotonic())

        if do_post:
            event.post('sub_%s' % Submission.get_id_secret(id), {
                'type': 'test-case',
                'id': max_position,
            })
            self._post_update_submission(id, state='test-case')

        SubmissionTestCase.objects.bulk_create(bulk_test_case_updates)
        usage = self._pending_usage
        if usage is not None and usage.attempt_id:
            db.transaction.on_commit(lambda: usage.record(updates))

    def on_malformed(self, packet):
        logger.error('%s: Malformed packet: %s', self.name, packet)
        json_log.exception(self._make_json_log(sub=self._working, info='malformed json packet'))

    def on_ping_response(self, packet):
        end = time.time()
        self._ping_average.append(end - packet['when'])
        self._time_delta.append((end + packet['when']) / 2 - packet['time'])
        self.latency = sum(self._ping_average) / len(self._ping_average)
        self.time_delta = sum(self._time_delta) / len(self._time_delta)
        self.load = packet['load']
        self._update_ping()

    def _finish_usage(self):
        usage = getattr(self, '_pending_usage', None)
        if usage is not None:
            try:
                usage.finish()
            except Exception:
                logger.exception('Could not record judging usage for %s', self.name)

    def _free_self(self, packet, state):
        if packet['submission-id'] != self._working:
            raise ValueError('Judge tried to finish a submission it was not assigned')
        # Scheduling takes JudgeList.lock. Do not acquire it while holding DB row locks.

        def release():
            if self._working != packet['submission-id']:
                return
            self._finish_usage()
            self._remote_preparing = False
            self._remote_run = None
            self.judges.on_judge_free(self, packet['submission-id'])
        db.transaction.on_commit(release)

    def _ping_thread(self):
        try:
            while True:
                self.ping()
                if self._stop_ping.wait(10):
                    break
        except Exception:
            logger.exception('Ping error in %s', self.name)
            self.close()
            raise

    def _make_json_log(self, packet=None, sub=None, **kwargs):
        data = {
            'judge': self.name,
            'address': self.judge_address,
        }
        if sub is None and packet is not None:
            sub = packet.get('submission-id')
        if sub is not None:
            data['submission'] = sub
        data.update(kwargs)
        return json.dumps(data)

    def _post_update_submission(self, id, state, done=False):
        if self._submission_cache_id == id:
            data = self._submission_cache
        else:
            self._submission_cache = data = Submission.objects.filter(id=id).values(
                'problem__is_public', 'contest_object_id',
                'contest_object__testing_start_time', 'contest_object__start_time',
                'user_id', 'problem_id', 'status', 'language__key',
            ).get()
            self._submission_cache_id = id

        if data.get('contest_object__testing_start_time') and timezone.now() < data['contest_object__start_time']:
            return
        if data['problem__is_public']:
            event.post('submissions', {
                'type': 'done-submission' if done else 'update-submission',
                'state': state, 'id': id,
                'contest': data['contest_object_id'],
                'user': data['user_id'], 'problem': data['problem_id'],
                'status': data['status'], 'language': data['language__key'],
                'organizations':
                [x[0] for x in Profile.objects.get(id=data['user_id']).organizations.values_list('id')],
            })

    def on_cleanup(self):
        db.connections.close_all()
