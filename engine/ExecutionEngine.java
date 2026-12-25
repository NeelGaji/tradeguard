import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.util.HashMap;
import java.util.Map;

/** Synthetic equity order state machine. No external venue connections. */
public class ExecutionEngine {
    enum Status { PENDING_NEW, NEW, PARTIALLY_FILLED, PENDING_CANCEL, FILLED, CANCELED, REJECTED }
    static final class Order {
        final long quantity;
        long filled;
        Status status = Status.PENDING_NEW;
        Order(long quantity) { this.quantity = quantity; }
    }
    record Event(String id, String orderId, String kind, long quantity) {}
    private final Map<String, Order> orders = new HashMap<>();
    private final Map<String, Event> seen = new HashMap<>();
    private final String mode;

    ExecutionEngine(String mode) { this.mode = mode; }

    String apply(Event event) {
        // Deliberate measured regression fixture, not a real optimization.
        if (mode.equals("slow")) {
            long start = System.nanoTime();
            while (System.nanoTime() - start < 10_000L) Thread.onSpinWait();
        }
        Order order = orders.get(event.orderId());
        Event previous = seen.putIfAbsent(event.id(), event);
        if (previous != null) {
            if (!previous.equals(event)) return "ID_CONFLICT";
            // Deliberately faulty candidate used to demonstrate the release gate.
            if (!(mode.equals("duplicate-fill") && event.kind().equals("FILL"))) return "DUPLICATE";
        }
        if (event.kind().equals("NEW")) {
            if (order != null || event.quantity() <= 0) return "INVALID";
            orders.put(event.orderId(), new Order(event.quantity()));
            return "APPLIED";
        }
        if (order == null) return "INVALID";
        switch (event.kind()) {
            case "ACK" -> {
                if (mode.equals("drop-ack")) return "DROPPED";
                if (order.status != Status.PENDING_NEW) return "INVALID";
                order.status = Status.NEW;
            }
            case "REJECT" -> {
                if (order.status != Status.PENDING_NEW) return "INVALID";
                order.status = Status.REJECTED;
            }
            case "FILL" -> {
                if (order.status != Status.NEW && order.status != Status.PARTIALLY_FILLED
                        && order.status != Status.PENDING_CANCEL
                        && !(mode.equals("late-fill") && order.status == Status.CANCELED)) return "INVALID";
                if (event.quantity() <= 0 || event.quantity() > order.quantity - order.filled) return "INVALID";
                order.filled += event.quantity();
                if (order.filled == order.quantity) order.status = Status.FILLED;
                else if (order.status != Status.PENDING_CANCEL) order.status = Status.PARTIALLY_FILLED;
            }
            case "CANCEL_REQUEST" -> {
                if (order.status != Status.NEW && order.status != Status.PARTIALLY_FILLED) return "INVALID";
                order.status = Status.PENDING_CANCEL;
            }
            case "CANCEL_ACK" -> {
                if (order.status != Status.PENDING_CANCEL) return "INVALID";
                order.status = Status.CANCELED;
            }
            case "CANCEL_REJECT" -> {
                if (order.status != Status.PENDING_CANCEL) return "INVALID";
                order.status = order.filled == 0 ? Status.NEW : Status.PARTIALLY_FILLED;
            }
            default -> { return "INVALID"; }
        }
        return "APPLIED";
    }

    void replay(BufferedReader reader) throws Exception {
        String line;
        int index = 0;
        while ((line = reader.readLine()) != null) {
            String[] parts = line.split("\\t", -1);
            if (parts.length != 4) throw new IllegalArgumentException("Expected four TSV fields");
            Event event = new Event(parts[0], parts[1], parts[2], Long.parseLong(parts[3]));
            String result = apply(event);
            Order order = orders.get(event.orderId());
            // Simulated processing cost, not a JVM benchmark or measured venue latency.
            long latency = 60 + (index++ % 11) * 4L + (event.kind().equals("FILL") ? 30 : 0);
            if (mode.equals("slow")) latency *= 2;
            System.out.printf("%s\t%s\t%s\t%s\t%d\t%d\t%d%n", event.id(), event.orderId(), result,
                order == null ? "MISSING" : order.status, order == null ? 0 : order.quantity,
                order == null ? 0 : order.filled, latency);
        }
    }

    public static void main(String[] args) throws Exception {
        String mode = args.length == 0 ? "clean" : args[0];
        if (!mode.equals("clean") && !mode.equals("duplicate-fill") && !mode.equals("slow")
                && !mode.equals("drop-ack") && !mode.equals("late-fill"))
            throw new IllegalArgumentException("Unknown candidate mode: " + mode);
        new ExecutionEngine(mode).replay(new BufferedReader(new InputStreamReader(System.in)));
    }
}
