"""FIFO latency estimates from camera arrival times and measured service costs.

No sleeping or frame dropping. Extra overhead is a sensitivity assumption, not
a measurement of camera capture, video writing, or preview work.
"""

from bisect import bisect_right
import math


def simulate_latency(arrivals, costs, extra_frame_ms=0., queue_capacity=180):
    if len(arrivals) != len(costs) or not arrivals:
        raise ValueError("Matching, nonempty arrival and service sequences required")
    if (not math.isfinite(extra_frame_ms) or extra_frame_ms < 0 or queue_capacity < 1
            or any(not math.isfinite(t) for t in arrivals)
            or any(b <= a for a, b in zip(arrivals, arrivals[1:]))
            or any(not math.isfinite(c) or c < 0 for c in costs)):
        raise ValueError("Increasing finite arrivals and nonnegative finite costs required")
    finished = arrivals[0]
    delays, waits, queued = [], [], []
    first_overflow = None
    for i, (arrival, cost) in enumerate(zip(arrivals, costs)):
        started = max(arrival, finished)
        finished = started + cost + extra_frame_ms / 1000
        waits.append(started - arrival)
        delays.append(finished - arrival)
        # Frames arriving while this frame is being processed wait in the queue.
        pending = max(0, bisect_right(arrivals, finished) - i - 1)
        queued.append(pending)
        if pending > queue_capacity and first_overflow is None:
            first_overflow = i
    return {"extra_frame_ms": extra_frame_ms, "max_completion_delay_seconds": max(delays),
            "final_completion_delay_seconds": delays[-1], "max_wait_seconds": max(waits),
            "max_queued_frames": max(queued), "first_overflow_sample": first_overflow,
            "completion_delays": delays, "waits": waits}
