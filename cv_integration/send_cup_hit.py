"""Send one test hit to an idle simulated table server."""

import argparse
import json
import math
import time


def send_cup_hit(url, cup_id, timeout=30.):
    from websockets.sync.client import connect

    with connect(url, compression=None, proxy=None, open_timeout=5, close_timeout=2) as socket:
        initial = json.loads(socket.recv(timeout=5))
        if initial.get("type") != "state" or initial.get("busy"):
            socket.close()
            raise ValueError("Expected an idle table state before sending the test hit")
        socket.send(json.dumps({"type": "cup_hit", "cup_id": cup_id}))
        deadline = time.monotonic() + timeout
        saw_busy = False
        while (remaining := deadline - time.monotonic()) > 0:
            message = json.loads(socket.recv(timeout=remaining))
            if message.get("type") == "error":
                socket.close()
                raise ValueError(message.get("message", "The table server rejected the hit"))
            if message.get("type") == "state":
                if message.get("busy"):
                    saw_busy = True
                elif saw_busy:
                    if any(cup.get("id") == cup_id and cup.get("status") == "parked"
                           for cup in message.get("cups", [])):
                        return message
                    socket.close()
                    raise ValueError(f"The table finished without parking cup {cup_id}")
        raise TimeoutError("Timed out waiting for the table to finish the hit")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url", help="WebSocket URL of the simulator, e.g. ws://127.0.0.1:8765")
    parser.add_argument("cup_id", type=int)
    parser.add_argument("--timeout", type=float, default=30., help="Seconds to wait for the final table state")
    args = parser.parse_args()
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("--timeout must be positive and finite")
    try:
        from websockets.exceptions import WebSocketException
    except ImportError as error:
        parser.exit(1, f"Install websockets (version 15 or later) to run this check: {error}\n")
    try:
        state = send_cup_hit(args.url, args.cup_id, args.timeout)
    except (ValueError, OSError, WebSocketException) as error:
        parser.exit(1, f"Cup-hit check failed: {error or 'no response before timeout'}\n")
    print(json.dumps(state, indent=2))


if __name__ == "__main__":
    main()
