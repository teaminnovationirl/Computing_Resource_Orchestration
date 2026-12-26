// Accepted: a buffered reader, a second class, and no newline at the end of the output.
import java.io.BufferedReader;
import java.io.IOException;
import java.io.InputStreamReader;
import java.util.StringTokenizer;

public class Main {
    public static void main(String[] args) throws IOException {
        Numbers in = new Numbers();
        long sum = 0;
        for (long n = in.next(); n > 0; n--) sum += in.next();
        System.out.print(sum);
    }
}

class Numbers {
    private final BufferedReader lines = new BufferedReader(new InputStreamReader(System.in));
    private StringTokenizer line = new StringTokenizer("");

    long next() throws IOException {
        while (!line.hasMoreTokens()) line = new StringTokenizer(lines.readLine());
        return Long.parseLong(line.nextToken());
    }
}
