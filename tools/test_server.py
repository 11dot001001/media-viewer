"""Run: python -m unittest discover -s tools -p test_server.py"""
import asyncio
import logging
import socket
import struct
import threading
import time
import unittest
import urllib.request
from unittest.mock import patch

import uvicorn

from mediaviewer import server as launcher


async def application(scope, receive, send):
    body = b'x' * (2 * 1024 * 1024) if scope['path'] == '/video' else b'OK'
    await send({'type': 'http.response.start', 'status': 200, 'headers': []})
    await send({'type': 'http.response.body', 'body': body})


class ServerTests(unittest.TestCase):
    def test_non_windows_uses_normal_uvicorn_startup(self):
        with patch.object(launcher.sys, 'platform', 'darwin'), patch.object(launcher.uvicorn, 'run') as run:
            launcher.run_server(application, 12345)
        run.assert_called_once_with(application, host='127.0.0.1', port=12345, log_level='warning')

    def test_windows_handles_reset_clients_and_keeps_serving(self):
        # Exercise real Uvicorn with a private ephemeral port; no user library.
        http = uvicorn.Server(uvicorn.Config(application, host='127.0.0.1', port=0,
                                           lifespan='off', log_level='warning'))
        failures, loop_errors, loops, records = [], [], [], []
        real_serve = http.serve

        async def serve():
            loop = asyncio.get_running_loop()
            loops.append(loop)
            loop.set_exception_handler(lambda loop, context: loop_errors.append(context))
            await real_serve()

        def start():
            try:
                launcher.run_server(application, 0)
            except BaseException as error:
                failures.append(error)

        handler = logging.Handler()
        handler.emit = records.append
        logger = logging.getLogger('uvicorn.error')
        logger.addHandler(handler)
        try:
            with patch.object(launcher.sys, 'platform', 'win32'), \
                    patch.object(launcher.uvicorn, 'Server', return_value=http), \
                    patch.object(http, 'serve', side_effect=serve):
                thread = threading.Thread(target=start, daemon=True)
                thread.start()
                try:
                    deadline = time.monotonic() + 10
                    while not http.started and not failures and time.monotonic() < deadline:
                        time.sleep(.01)
                    self.assertFalse(failures)
                    self.assertTrue(http.started, 'server did not start')
                    self.assertIsInstance(loops[0], asyncio.SelectorEventLoop)
                    port = http.servers[0].sockets[0].getsockname()[1]
                    for _ in range(30):
                        with socket.create_connection(('127.0.0.1', port), timeout=3) as client:
                            client.sendall(b'GET /video HTTP/1.1\r\nHost: localhost\r\n\r\n')
                            self.assertTrue(client.recv(1024))
                            # RST instead of graceful close, as in the reported error.
                            client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                                              struct.pack('hh' if launcher.sys.platform == 'win32' else 'ii', 1, 0))
                    with urllib.request.urlopen(f'http://127.0.0.1:{port}/', timeout=3) as response:
                        self.assertEqual(response.read(), b'OK')
                finally:
                    http.should_exit = True
                    thread.join(10)
                self.assertFalse(thread.is_alive(), 'server did not shut down')
            self.assertFalse(failures)
            self.assertFalse(loop_errors)
            self.assertFalse([r for r in records if r.levelno >= logging.ERROR])
        finally:
            logger.removeHandler(handler)


if __name__ == '__main__':
    unittest.main()
