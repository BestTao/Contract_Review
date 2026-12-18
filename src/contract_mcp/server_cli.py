from argparse import ArgumentParser, Namespace


DEFAULT_HOST = "127.0.0.1"


def parse_server_args(default_port: int) -> Namespace:
    parser = ArgumentParser()
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=default_port)
    return parser.parse_args()

