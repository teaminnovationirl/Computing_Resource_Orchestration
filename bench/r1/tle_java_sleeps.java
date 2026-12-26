// Time Limit Exceeded 0/10: uses no CPU at all, but the limit is on the time that passes.
public class Main {
    public static void main(String[] args) throws InterruptedException {
        Thread.sleep(60_000);
        System.out.println(0);
    }
}
