"""Measure shot coverage for every start phase of a one-frame-per-second sampler."""

from collections import Counter

FPS = 30
# Zero-based frame numbers. The last boundary is the exclusive end of the clip.
BOUNDARIES = (0, 46, 69, 125, 178, 231, 256, 284, 335, 391)
SHOTS = tuple(zip(BOUNDARIES, BOUNDARIES[1:]))
RETURN_SHOT = (256, 284)


def missing_shots(samples):
    samples = tuple(samples)
    return tuple(
        (start, stop) for start, stop in SHOTS
        if not any(start <= frame < stop for frame in samples)
    )


def main():
    misses = [
        missing_shots(range(phase, BOUNDARIES[-1], FPS))
        for phase in range(FPS)
    ]
    counts = Counter(len(row) for row in misses)
    return_misses = sum(RETURN_SHOT in row for row in misses)
    midpoints = [(start + stop - 1) // 2 for start, stop in SHOTS]
    print("Sampling phases:", len(misses))
    print("Phases covering every shot:", counts[0])
    print("Phases missing at least one shot:", len(misses) - counts[0])
    print("Phases missing the return shot:", return_misses)
    print("Shots missed with one known midpoint per shot:", len(missing_shots(midpoints)))
    if counts != Counter({0: 18, 1: 10, 2: 2}) or return_misses != 2 or missing_shots(midpoints):
        raise SystemExit("Unexpected coverage for the documented fixture")


if __name__ == "__main__":
    main()
