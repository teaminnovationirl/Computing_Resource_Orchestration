// Runtime Error 0/10: the right sum, but the program ends with exit code 3.
#include <cstdlib>
#include <iostream>

int main() {
    int n;
    long long x, sum = 0;
    std::cin >> n;
    while (n-- > 0 && std::cin >> x) sum += x;
    std::cout << sum << std::endl;
    std::exit(3);
}
