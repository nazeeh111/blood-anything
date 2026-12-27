import sys

print(sys.stdin.buffer.read().count(b"\n"))
