# Judging usage in Clue Monitor

Clue Monitor serves site and organization totals. The OJ no longer serves the two
judging usage pages or the historical backfill command. Its bridge sends no requests
to the monitor and makes no writes to the old MariaDB aggregate.

## What counts

An accepted ACK starts one attempt. The existing locked submission read includes
the lowest organization ID attached to the submitted problem, or zero for an
unowned problem. It uses the submitted problem even for a mirror. The ACK also
captures the accounting day in `JUDGING_USAGE_TIME_ZONE` (defaults to
`DEFAULT_USER_TIME_ZONE`) and whether `rejudged_date` is set. Changing ownership,
rejudging the same submission or crossing midnight cannot reclassify an earlier
attempt. An unacknowledged assignment emits nothing.

After grading begins, the bridge counts committed testcase positions once in
packet order. It ignores negative and non-finite times. Compilation errors count
as one attempt with zero seconds. Interrupted runs retain completed testcase time.
A remote preparation retry gets a new attempt ID when acknowledged. The separate
queue timing feed still measures initial runs only.

The in-memory queue receives a random attempt ID, day, organization ID, kind
(`normal` or `rejudge`) and integer microseconds. The writer assigns a sequence
in the existing SQLite generation. Replaying the same attempt ID is idempotent.
Historical attempts and time remain in Monitor's unclassified group. Historical
rejudge counts already belong to the old total and are used only for verification.

## Configuration

Without the optional overlays, collection is off. The grading-begin replay guard
remains active. For a configured bridge, layer `docker-compose.queue.yml` followed
by `docker-compose.usage.yml` on top of the existing deployment files. The former
mounts the shared spool directory. Keep these settings on the bridge only.

- Set `BRIDGE_USAGE_MODE=events` and preserve `BRIDGE_USAGE_GENERATION`. This
  release rejects the old dual-write setting. Validate the environment before
  replacing a running bridge.
- Keep the existing `/run/clue-queue/usage.sqlite3` and its read-only exporter
  mount. A missing file or mismatched generation is never initialized by the
  writer. The timing feed uses a separate file in the same directory.
- The queue holds 8,192 events. The writer drains batches of up to 512 with
  a two-second idle interval. Retain up to 30 days or 500,000 attempts,
  whichever limit is reached first. The page limit is 40,960 pages. Reserve
  extra space for SQLite's temporary journal.
- A crash can lose unflushed events. Inspect heartbeat age, sequence lag, the
  oldest retained sequence, pending events, write failures, loss and unclean
  shutdown counters. Treat any continuity gap as a reconciliation incident.
  Keep grading available during monitor downtime.

## Moving from dual writes

1. Verify a real rejudge and the accounting day boundary. Compare attempts,
   rejudges and time for the site and every organization. Verify both event
   kinds independently. Stop the rollout if coverage is uncertain.
2. Pause new work across all submission and rejudge entry points. Wait for
   QU/P/G, rejudge jobs, commit callbacks and the writer queue to drain.
   The bridge marks unfinished submissions as internal errors at startup.
   Stop only the idle bridge. Verify clean shutdown and wait for the monitor
   cursor to reach the final local sequence.
3. Record the generation, last dual-write sequence and aggregate checksum.
   Back up the old table, the spool and the monitor replica including its
   history, deduplication keys and cursor. Test restore on separate copies.
   Check the final totals against the original import plus events through
   that sequence. Do not reimport the snapshot.
4. Review the migration plan and apply migration 0292. It removes the Django
   model from migration state only. Forward and reverse leave the physical
   table and data intact. Keep all historical migrations. Retire the old web
   reports at the switch and refresh translations.
5. Start the bridge in events mode with the same generation and files. Verify
   judge reconnections, both heartbeats and the monitor cursor before resuming
   work. Check that the next event advances the previous sequence and that
   neither retired URL serves a report.

## Recovery

Restore a failed monitor on a separate copy and replay from its last verified
cursor while the source still retains that range. Preserve the original import
and sequence. Do not clear a continuity fault or advance the cursor manually.
If reverting to dual writes is necessary, drain again, restore the matching
release and configuration, and reconcile only the interval after the saved
boundary once. Keep the old reports closed until every total matches. Removing
the physical history requires a separate decision and a verified backup.
