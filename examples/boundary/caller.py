import os
import sys

sys.path.insert(0, os.environ["BA_BUILD"])
from native import exports

if sys.argv[1] == "split":
    twice = exports["twice"]
    total = 0
    for i in range(150000):
        total += twice(i)
else:
    total = exports["work"](150000)

print(total)
