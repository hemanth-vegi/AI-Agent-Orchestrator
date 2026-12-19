"""A small terminal demo of a ball bouncing under gravity."""

import argparse
import sys
import time


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--frames", type=int, default=160, help="number of simulation frames")
    parser.add_argument("--width", type=int, default=42, help="terminal field width")
    parser.add_argument("--height", type=int, default=14, help="terminal field height")
    parser.add_argument("--delay", type=float, default=0.04, help="seconds between frames")
    args = parser.parse_args()
    if args.frames < 1 or args.width < 5 or args.height < 5 or args.delay < 0:
        parser.error("frames must be positive, width and height at least 5, and delay non-negative")
    return args


def draw(width, height, x, y):
    """Render the field with the ball rounded to the nearest character cell."""
    ball_x = round(x)
    ball_y = round(y)
    lines = ["+" + "-" * (width - 2) + "+"]
    for row in range(1, height - 1):
        contents = [" "] * (width - 2)
        if row == ball_y:
            contents[ball_x - 1] = "O"
        lines.append("|" + "".join(contents) + "|")
    lines.append("+" + "-" * (width - 2) + "+")
    return "\n".join(lines)


def main():
    args = parse_args()
    left, right = 1.0, args.width - 2.0
    ceiling, floor = 1.0, args.height - 2.0
    x, y = left + 2.0, ceiling
    vx, vy = 7.0, 0.0
    gravity = 9.8
    dt = 0.08
    animate = sys.stdout.isatty()

    if animate:
        sys.stdout.write("\033[2J")

    for _ in range(args.frames):
        frame = draw(args.width, args.height, x, y)
        if animate:
            sys.stdout.write("\033[H" + frame + "\n")
            sys.stdout.flush()
            time.sleep(args.delay)

        x += vx * dt
        y += vy * dt + 0.5 * gravity * dt * dt
        vy += gravity * dt

        if x > right:
            x, vx = right, -abs(vx) * 0.9
        elif x < left:
            x, vx = left, abs(vx) * 0.9

        if y > floor:
            y = floor
            vy = -vy * 0.82
            if abs(vy) < 1.0:
                vy = 0.0
                vx *= 0.98
        elif y < ceiling:
            y, vy = ceiling, abs(vy) * 0.8

    if not animate:
        print(draw(args.width, args.height, x, y))
        print("Run in a terminal to see the animation.")


if __name__ == "__main__":
    main()
