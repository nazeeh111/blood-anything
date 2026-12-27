def twice(x):
    return x * 2 % 1777

def work():
    total = 0
    for i in range(150000):
        total += twice(i)
    return total

print(work())
