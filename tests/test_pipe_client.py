from app.ipc.pipe_client import PipeClient


def main():
    client = PipeClient()

    print("Connecting to service...")
    client.connect()

    print("Connected.")

    change = client.receive()

    print("Received change:")
    print(change)

    client.close()


if __name__ == "__main__":
    main()