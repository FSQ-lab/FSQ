# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Guest-only byte-transparent replacement of the original fixed socat forwarding."""

from __future__ import annotations

import select
import socket
import threading

from rule_support import BlockedRule


def start(command, guard):
    guard()
    if command != ["socat", "tcp-listen:9222,fork", "tcp:localhost:1337"]:
        raise BlockedRule("socat_variant_not_implemented")
    ready = threading.Event()
    failures = []

    def relay(client):
        with client, socket.create_connection(("127.0.0.1", 1337), timeout=30) as server:
            readers = [client, server]
            peers = {client: server, server: client}
            while readers:
                readable, _, _ = select.select(readers, [], [], 30)
                for source in readable:
                    data = source.recv(65536)
                    if data:
                        peers[source].sendall(data)
                    else:
                        peers[source].shutdown(socket.SHUT_WR)
                        readers.remove(source)

    def listen():
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
                listener.bind(("127.0.0.1", 9222))
                listener.listen()
                ready.set()
                while True:
                    client, _ = listener.accept()
                    threading.Thread(target=relay, args=(client,), daemon=True).start()
        except OSError as error:
            failures.append(type(error).__name__)
            ready.set()

    thread = threading.Thread(target=listen, daemon=True)
    thread.start()
    if not ready.wait(10) or failures:
        raise BlockedRule("guest_cdp_forwarding_unavailable", "environment")
    return thread
