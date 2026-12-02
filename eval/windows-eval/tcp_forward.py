# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Guest-only bounded byte-transparent replacement of fixed socat forwarding."""

from __future__ import annotations

import select
import socket
import threading

from rule_support import BlockedRule


class Forwarder:
    def __init__(self):
        self.stopped = threading.Event()
        self.ready = threading.Event()
        self.failures = []
        self.sockets = []
        self.threads = []
        self.lock = threading.Lock()
        self.spawn(self.listen)

    def spawn(self, target, *args):
        with self.lock:
            thread = threading.Thread(target=target, args=args, daemon=True)
            self.threads.append(thread)
            thread.start()

    def relay(self, client):
        try:
            with client, socket.create_connection(("127.0.0.1", 1337), timeout=2) as server:
                with self.lock:
                    self.sockets.append(server)
                readers = [client, server]
                peers = {client: server, server: client}
                while readers and not self.stopped.is_set():
                    readable, _, _ = select.select(readers, [], [], 0.25)
                    for source in readable:
                        data = source.recv(65536)
                        if data:
                            peers[source].sendall(data)
                        else:
                            peers[source].shutdown(socket.SHUT_WR)
                            readers.remove(source)
        except (OSError, ValueError):
            pass  # Disconnects never imply a successful observation or score.

    def listen(self):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
                listener.bind(("127.0.0.1", 9222))
                listener.listen()
                listener.settimeout(0.25)
                with self.lock:
                    self.sockets.append(listener)
                self.ready.set()
                while not self.stopped.is_set():
                    try:
                        client, _ = listener.accept()
                    except TimeoutError:
                        continue
                    with self.lock:
                        self.sockets.append(client)
                    self.spawn(self.relay, client)
        except OSError as error:
            if not self.stopped.is_set():
                self.failures.append(type(error).__name__)
            self.ready.set()

    def close(self):
        self.stopped.set()
        with self.lock:
            sockets = list(self.sockets)
        for channel in sockets:
            try:
                channel.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            channel.close()
        # Listener is joined first, so no additional relay thread can appear.
        for thread in list(self.threads):
            thread.join(timeout=5)
            if thread.is_alive():
                raise BlockedRule("guest_cdp_forwarding_cleanup_failed", "environment")


def start(command, guard):
    guard()
    if command != ["socat", "tcp-listen:9222,fork", "tcp:localhost:1337"]:
        raise BlockedRule("socat_variant_not_implemented")
    forwarder = Forwarder()
    if not forwarder.ready.wait(10) or forwarder.failures:
        forwarder.close()
        raise BlockedRule("guest_cdp_forwarding_unavailable", "environment")
    return forwarder
