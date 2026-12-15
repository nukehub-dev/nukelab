-- Drain the sanitized live-work fixture before the upgrade checkpoint.
-- The rehearsal uses this to prove the guard blocks an unsafe cutover and that
-- the same rows can be drained without deleting history.

BEGIN;

UPDATE servers
SET status = 'stopped',
    stopped_at = (now() AT TIME ZONE 'UTC'),
    updated_at = (now() AT TIME ZONE 'UTC')
WHERE id = '66666666-6666-4666-8666-666666666666'
  AND status IN ('pending', 'starting', 'running');

UPDATE server_queue
SET status = 'cancelled',
    error_message = 'drained by upgrade rehearsal',
    updated_at = (now() AT TIME ZONE 'UTC')
WHERE id = '77777777-7777-4777-8777-777777777777'
  AND status IN ('pending', 'starting');

COMMIT;
