# Gunicorn serves market analytics and bounded, transient read-only Positions
# requests. Persistent market-data collection remains a separate process.

import os
import tempfile
import time

# Both workers share one cache of API responses (web/cache.py) and each exchange's
# allowance (web/limits.py): files in the service's private /tmp. This file runs again
# on reload, and each run begins a new generation of responses, so a deploy never
# serves what the old code stored.
os.environ["OVERSEER_CACHE_DIR"] = os.path.join(tempfile.gettempdir(), "overseer-cache")
os.environ["OVERSEER_CACHE_GENERATION"] = str(time.time_ns())

bind = "127.0.0.1:8000"
workers = 2
# Threads mostly wait, for exchanges or for one of the worker's four database
# connections (ReadStorage), so answers already cached still find a free one.
worker_class = "gthread"
threads = 16

# Fail a genuinely wedged request, but leave enough room for a cold database
# query. SIGTERM/SIGQUIT then gives in-flight requests the same grace period.
timeout = 30
graceful_timeout = 30

# Nginx is the only expected peer. Trust its scheme header, not headers sent
# directly by arbitrary network clients.
forwarded_allow_ips = "127.0.0.1"

# stdout/stderr are captured by systemd and available through journalctl.
# Each access line ends with the request's duration, so slow endpoints show up
# in real traffic: journalctl -u overseer-web | grep -E ' [0-9]{4,}ms$'
# The visitor's address is left out: nothing here needs to know who asked. A
# reload keeps the old format, so a change to it needs a restart.
accesslog = "-"
access_log_format = '%(t)s "%(r)s" %(s)s %(b)s "%(f)s" "%(a)s" %(M)sms'
errorlog = "-"
capture_output = True
proc_name = "overseer-web"


def post_worker_init(worker):
    """Runs in each worker once it has the site. One of them keeps what the busiest pages
    ask for ready for the next visitor (web/ready.py)."""
    from web.ready import keep_ready

    keep_ready(worker.wsgi, os.path.join(os.environ["OVERSEER_CACHE_DIR"], "ready.lock"))
