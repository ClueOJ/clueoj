import logging
import threading
import time
from socketserver import TCPServer, ThreadingMixIn


class ThreadingTCPListener(ThreadingMixIn, TCPServer):
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(self, address, handler, slots=None):
        self.slots = slots
        self.next_warning = 0
        super().__init__(address, handler)

    def process_request(self, request, client_address):
        # Reject excess sockets before allocating a thread or opening a DB session.
        if self.slots is not None and not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            now = time.monotonic()
            if now >= self.next_warning:
                logging.getLogger('judge.bridge').warning('Judge connection limit reached on %s', self.server_address)
                self.next_warning = now + 30
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            if self.slots is not None:
                self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            if self.slots is not None:
                self.slots.release()


class Server:
    def __init__(self, addresses, handler, max_connections=None):
        if max_connections is not None and max_connections < 1:
            raise ValueError('max_connections must be positive')
        slots = threading.BoundedSemaphore(max_connections) if max_connections is not None else None
        self.servers = [ThreadingTCPListener(address, handler, slots) for address in addresses]
        self._shutdown = threading.Event()

    def serve_forever(self):
        threads = [threading.Thread(target=server.serve_forever) for server in self.servers]
        for thread in threads:
            thread.daemon = True
            thread.start()
        try:
            self._shutdown.wait()
        except KeyboardInterrupt:
            self.shutdown()
        finally:
            for thread in threads:
                thread.join()

    def shutdown(self):
        for server in self.servers:
            server.shutdown()
        self._shutdown.set()
