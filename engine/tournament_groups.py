"""Group draws, qualification and knockout seed order."""

from fractions import Fraction
from itertools import permutations


def validate_draw(config, team_ids):
    if not isinstance(config, dict) or set(config) != {"groups", "format"}:
        raise ValueError("Provide groups and a group format.")
    groups = config["groups"]
    if not isinstance(groups, list) or not 2 <= len(groups) <= 4:
        raise ValueError("Choose 2 to 4 groups.")
    formats = ["round_robin", "double_round_robin"]
    if len(groups) == 2:
        formats.append("ipl_style")
    if config["format"] not in formats:
        raise ValueError("Invalid group format. IPL style requires two groups.")
    if any(not isinstance(group, list) for group in groups):
        raise ValueError("Invalid group assignments.")
    assigned = [tid for group in groups for tid in group]
    if (
        any(type(tid) is not int or tid <= 0 for tid in assigned)
        or len(set(assigned)) != len(assigned)
        or sorted(assigned) != sorted(team_ids)
    ):
        raise ValueError("Assign every selected team exactly once.")
    sizes = list(map(len, groups))
    minimum = 4 if len(groups) == 3 else 3
    if min(sizes) < minimum or max(sizes) - min(sizes) > 1:
        raise ValueError(
            f"Each group needs at least {minimum} teams. Sizes may differ by at most one."
        )


def cross_rounds(a, b):
    """Rotate the smaller group against the larger, with a bye if uneven."""
    size = max(len(a), len(b))
    for offset in range(size):
        pairs = []
        for i, home in enumerate(a):
            j = (i + offset) % size
            if j < len(b):
                pairs.append((home, b[j]) if offset % 2 == 0 else (b[j], home))
        yield pairs


def tables(groups, standings):
    membership = {tid: i for i, group in enumerate(groups) for tid in group}
    result = [[] for group in groups]
    for row in standings:
        result[membership[row.team_id]].append(row)
    return result


def seeds(rows, standings):
    """Return opening pairs in bracket order. Standings supply format tie order."""
    a, b = rows[:2]

    def pair(x, y):
        return x.team_id, y.team_id

    if len(rows) == 2:
        return [pair(a[0], b[1]), pair(b[0], a[1])]
    if len(rows) == 4:
        c, d = rows[2:]
        return [pair(a[0], b[1]), pair(c[0], d[1]), pair(b[0], a[1]), pair(d[0], c[1])]

    rank = {row.team_id: i for i, row in enumerate(standings)}

    def performance(i):
        third = rows[i][2]
        return (-Fraction(third.points, third.played or 1), rank[third.team_id])

    best, second = sorted(range(3), key=performance)[:2]
    # Two winners face third-place qualifiers. The remaining winner plays
    # a runner-up, leaving two runners-up from different groups to meet.
    for x, y, z in permutations(range(3)):
        if x != second and y != best:
            return [
                pair(rows[x][0], rows[second][2]),
                pair(rows[y][1], rows[z][1]),
                pair(rows[y][0], rows[best][2]),
                pair(rows[z][0], rows[x][1]),
            ]
