"""End-to-end caller. Both implementations receive exactly the same Python strings."""
import json
import os
import sys

if sys.argv[1] == "original":
    from upstream.levenshtein_distance import levenshtein_distance_optimized as distance
else:
    sys.path.insert(0, os.environ["BA_BUILD"])
    from native import exports

    def distance(left, right):
        return exports["distance"](left.encode("utf-32le"), right.encode("utf-32le"), 4)


def work(data):
    total = 0
    for _ in range(data.get("repeat", 1)):
        total += distance(data["left"], data["right"])
    return total


print(json.dumps(work(json.load(sys.stdin))))
