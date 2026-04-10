import app as application

workers = 1
worker_class = "gthread"
threads = 4
timeout = 120
bind = "0.0.0.0:10000"  # Render always uses 10000; $PORT not available in conf file


def post_fork(server, worker):
    """
    Called in the worker process after forking from master.
    Start the WebSocket and scheduler here so they run in the worker's
    memory space and share _tracked_orders/_fill_buffer with Flask threads.
    """
    application.start_tradovate_ws()
    if not application.scheduler.running:
        application.scheduler.start()
