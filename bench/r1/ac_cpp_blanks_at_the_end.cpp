// Accepted: the right sum, then blanks and empty lines, which do not count.
#include <iostream>

int main() {
    int n;
    long long x, sum = 0;
    std::cin >> n;
    while (n-- > 0 && std::cin >> x) sum += x;
    std::cout << sum << "  \t\n\n  \n";
}
