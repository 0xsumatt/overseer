-- What fills the disk, largest table first, and how much of it came lately:
--   docker compose exec -T timescaledb psql -U postgres -d overseer < deploy/database-size.sql
SELECT hypertable_name AS "table", pg_size_pretty(sum(total_bytes)) AS size,
       pg_size_pretty(sum(total_bytes) FILTER (WHERE range_start > now() - interval '30 days'))
           AS "from the last 30 days"
FROM timescaledb_information.hypertables
CROSS JOIN LATERAL chunks_detailed_size(format('%I.%I', hypertable_schema, hypertable_name)::regclass)
JOIN timescaledb_information.chunks USING (hypertable_name, chunk_name)
GROUP BY 1 ORDER BY sum(total_bytes) DESC;
