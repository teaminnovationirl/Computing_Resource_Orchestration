# Wrong Answer 5/10: drops every minus sign, so cases 2, 4, 5, 8 and 9 come out wrong.
import sys

numbers = [abs(int(word)) for word in sys.stdin.read().split()]
print(sum(numbers[1:numbers[0] + 1]))
