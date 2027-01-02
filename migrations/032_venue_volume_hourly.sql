-- Exchanges' volumes are read hourly now, by a job of that name. The daily one's
-- heartbeat would stay on /health and in the daily digest for ever, since nothing else
-- prunes job_runs.
DELETE FROM job_runs WHERE job_id = 'venue_volume:daily';
