import sys


def subtotal(n: int) -> int:
    total = 0
    for i in range(n):
        total += i % 7
    return total


if __name__ == "__main__":
    print(subtotal(int(sys.argv[1])))
