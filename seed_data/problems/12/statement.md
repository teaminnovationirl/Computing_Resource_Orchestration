# Sum of N integers

A shop closes for the day, and its till has kept a list of numbers: money that came in is positive, money that went out is negative. Add them all up.

## Input

- The first line holds one integer N, how many numbers follow.
- After it come the N integers, separated by spaces or line breaks.

## Output

Print one integer: the sum of the N numbers.

## Limits

- N is from 1 to 1,000.
- Each number is from -2,147,483,648 to 2,147,483,647.
- The sum may not fit into 32 bits. Use `long long` in C and C++ and `long` in Java. Python's integers have no limit.

## The samples

In sample 1, 12 - 5 + 0 + 8 is 15. In sample 2 each number fits into 32 bits, but their sum does not.
