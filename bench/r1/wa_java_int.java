// Wrong Answer 7/10: an int sum, which Java wraps around in cases 7, 8 and 10.
import java.util.Scanner;

public class Main {
    public static void main(String[] args) {
        Scanner in = new Scanner(System.in);
        int n = in.nextInt();
        int sum = 0;
        for (int i = 0; i < n; i++) sum += in.nextInt();
        System.out.println(sum);
    }
}
