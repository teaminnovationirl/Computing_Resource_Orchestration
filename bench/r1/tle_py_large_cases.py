# Time Limit Exceeded 8/10: right for few numbers, never done with 1,000 of them (cases 9 and 10).
import sys

numbers = [int(word) for word in sys.stdin.read().split()]
while numbers[0] >= 1000:
    pass
print(sum(numbers[1:]))
