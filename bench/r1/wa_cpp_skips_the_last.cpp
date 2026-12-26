// Wrong Answer 1/10: one number too few. Only case 6, whose last number is 0, comes out right.
#include <iostream>

int main() {
    int n;
    long long x, sum = 0;
    std::cin >> n;
    for (int i = 1; i < n; i++) {
        std::cin >> x;
        sum += x;
    }
    std::cout << sum << "\n";
}
