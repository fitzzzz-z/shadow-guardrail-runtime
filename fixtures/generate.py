"""Generate hourly synthetic bars. Timestamps are UTC milliseconds; prices are cents."""
import argparse
from pathlib import Path

SEED = 1729
START = 1704067200  # 2024-01-01 UTC
PERIOD = 3600


def generate():
    state = SEED
    price = 10000
    lines = ["ts,open,high,low,close,volume,confirm"]
    for hour in range(264):
        state = (1664525 * state + 1013904223) % 2**32
        drift = 8 if hour % 60 < 30 else -8
        end = price + drift + (state >> 16) % 31 - 15
        high = max(price, end) + 1 + state % 8
        low = min(price, end) - 1 - state % 7
        prices = [f"{v // 100}.{v % 100:02d}" for v in (price, high, low, end)]
        if hour != 144:
            fields = [str((START + PERIOD * hour) * 1000), *prices,
                      str(100 + state % 900), "0" if hour == 175 else "1"]
            lines.append(",".join(fields))
        price = end
    return ("\n".join(lines) + "\n").encode("ascii")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.write_bytes(generate())
