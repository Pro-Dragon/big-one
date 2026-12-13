"""Pipe server test — requires admin on Windows.

This is a manual integration test. It creates
the named pipe and waits for a client.
"""
import time

from service.models import Action, FileChange
from service.pipe_server import PipeServer


def server():
    pipe = PipeServer()
    pipe.create()

    print("Waiting for client...")
    pipe.wait_for_client()
    print("Client connected.")

    changes = [
        FileChange(
            action=Action.INDEX,
            file_id=123,
            path=r"C:\Users\test.txt",
        ),
    ]

    pipe.send(changes)

    time.sleep(1)
    pipe.close()


if __name__ == "__main__":
    server()