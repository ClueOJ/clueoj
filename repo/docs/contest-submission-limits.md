# Contest submission limits

`Contest.max_pending_submissions` controls how many unfinished submissions each
user can have when submitting to that contest. Only superusers can change it,
in Django Admin's existing Settings section. Other contest administrators see
the value as read-only, even if they have every contest permission. The field
does not appear in the website's contest create/edit forms, including for
superusers. Submitted values outside the permitted admin form are ignored.

When the contest settings summary is enabled, an explicitly configured limit is
shown immediately after the per-problem submission-cap notice, in the viewer's
language. Inherited site limits do not add a notice.

- Blank (`NULL`) uses the current `DMOJ_SUBMISSION_LIMIT` site setting (default 2).
- A positive integer sets the limit, including values such as 99 or 999.
- Zero, negative values and non-integer form input are rejected. There is no
  special unlimited value. A database constraint also rejects zero and negatives.
- Users with `judge.spam_submission` continue to bypass admission queue limits.

The destination contest selects the limit. Submissions made in a live, virtual or
spectator participation use its configured limit. Merely joining a contest does
not apply its limit to a submission for a problem outside that contest. Batch
submissions use their batch's destination contest before switching the target
user's participation, and check the target user's permissions.

Unfinished submissions across the whole site consume the user's slots, including
hidden offline submissions and submissions from other contests. Queued (`QU`),
processing (`P`) and grading (`G`) submissions count. Completed (`D`), internal
error (`IE`), compile error (`CE`) and aborted (`AB`) submissions do not count;
submissions with a non-null `rejudged_date` are excluded as before. Consequently,
unfinished contest submissions can block practice submissions after leaving the
contest until the user's count falls below the site limit.

At limit N, admission is allowed only while the unfinished count is below N.
Ordinary submit/resubmit returns HTTP 429 when full. Batch rows wait and retry.
Both paths share the quota helper and the Profile row lock so simultaneous web
and batch requests cannot claim the same final slot.

Changing the setting affects subsequent admissions. Lowering the limit never
aborts submissions already received; new admissions wait until the count falls
below the new limit. `ContestProblem.max_submissions` still independently limits
the total number of submissions per problem. Cloning a contest copies its
`max_pending_submissions`, including `NULL`.

Run `python3 manage.py migrate --noinput` before restarting the web and Celery
workers. `0261_contest_max_pending_submissions` adds the quota field and constraint;
`0262_merge_empty_tests_contest_pending` joins it with main's
`0261_problem_data_tests_applied_empty`. This supports both an upgraded main
database and local databases where the quota migration has already been applied.
Existing contests inherit the site limit without a data backfill. No bridge or
judge client update is required; actual parallel grading still depends on
available compatible judges.

Relevant tests:

```sh
python3 manage.py test judge.models.tests.test_submission_limits \
  judge.tests.test_submission_limit_migrations \
  judge.models.tests.test_batch_submit \
  judge.models.tests.test_batch_submit_concurrency \
  judge.models.tests.test_contest \
  judge.models.tests.test_exam_offline \
  judge.models.tests.test_exam_offline_concurrency --noinput --keepdb
```
