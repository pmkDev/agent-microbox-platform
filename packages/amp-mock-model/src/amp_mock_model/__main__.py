"""Run the mock model as a service: ``python -m amp_mock_model --port 8080``."""

import argparse

import uvicorn

from amp_mock_model.app import create_app


def main() -> None:
    parser = argparse.ArgumentParser(description="Deterministic Messages API mock model.")
    parser.add_argument("--host", default="127.0.0.1", help="address to listen on")
    parser.add_argument("--port", type=int, default=8080, help="port to listen on")
    args = parser.parse_args()
    uvicorn.run(create_app(), host=args.host, port=args.port, lifespan="off", log_level="info")


if __name__ == "__main__":
    main()
