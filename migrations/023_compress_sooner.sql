-- ---------------------------------------------------------------------------
-- Compress the snapshot tables after two days instead of seven.
--
-- orderbook_snapshots (one best bid/ask per market per minute, about 354,000
-- rows a day at 246 markets), depth_snapshots and execution_samples are each
-- written once, when captured, and only read back after that, so compressing
-- sooner costs nothing but a little CPU when the spread chart or a heatmap
-- reads older days. Compression works on whole chunks, and a chunk only
-- compresses once its newest row is past the threshold: with the default
-- 7-day chunks, a 2-day threshold would still leave 2-9 days uncompressed, so
-- new chunks are made one day long too (existing chunks keep their length),
-- which leaves 2-3 days.
--
-- The last statement of each table compresses whatever is already old enough,
-- rather than waiting for the policy's next run; chunks already compressed are
-- skipped, so the file can be applied again safely.
-- ---------------------------------------------------------------------------
SELECT set_chunk_time_interval('orderbook_snapshots', INTERVAL '1 day');
SELECT remove_compression_policy('orderbook_snapshots', if_exists => TRUE);
SELECT add_compression_policy('orderbook_snapshots', INTERVAL '2 days', if_not_exists => TRUE);
SELECT compress_chunk(chunk, if_not_compressed => TRUE)
FROM show_chunks('orderbook_snapshots', older_than => INTERVAL '2 days') AS chunk;

SELECT set_chunk_time_interval('depth_snapshots', INTERVAL '1 day');
SELECT remove_compression_policy('depth_snapshots', if_exists => TRUE);
SELECT add_compression_policy('depth_snapshots', INTERVAL '2 days', if_not_exists => TRUE);
SELECT compress_chunk(chunk, if_not_compressed => TRUE)
FROM show_chunks('depth_snapshots', older_than => INTERVAL '2 days') AS chunk;

SELECT set_chunk_time_interval('execution_samples', INTERVAL '1 day');
SELECT remove_compression_policy('execution_samples', if_exists => TRUE);
SELECT add_compression_policy('execution_samples', INTERVAL '2 days', if_not_exists => TRUE);
SELECT compress_chunk(chunk, if_not_compressed => TRUE)
FROM show_chunks('execution_samples', older_than => INTERVAL '2 days') AS chunk;
