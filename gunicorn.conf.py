import app as application

workers = 1
worker_class = "gthread"
threads = 4
timeout = 120
bind = "0.0.0.0:10000"  # Render always uses 10000; $PORT not available in conf file


def post_fork(server, worker):
    """
    Called in the worker process after forking from master.
    Scheduler threads and the WebSocket connection don't survive the fork,
    so we restart them here in the worker's memory space.
    """
    application.startup()
