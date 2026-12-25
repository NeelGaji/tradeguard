import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.lang.management.ManagementFactory;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.List;
import java.util.Locale;

/** Dependency-free, in-process microbenchmark of ExecutionEngine.apply only. */
public class ExecutionBenchmark {
    static volatile long sink;
    static long gcCount() {
        return ManagementFactory.getGarbageCollectorMXBeans().stream()
            .mapToLong(b -> Math.max(0, b.getCollectionCount())).sum();
    }
    static long gcMillis() {
        return ManagementFactory.getGarbageCollectorMXBeans().stream()
            .mapToLong(b -> Math.max(0, b.getCollectionTime())).sum();
    }
    static long percentile(long[] sorted, double p) {
        return sorted[(int)Math.ceil(sorted.length * p) - 1];
    }
    static void run(List<ExecutionEngine.Event> events, String mode, int repeats, boolean timed) {
        long[] times = timed ? new long[events.size() * repeats] : null;
        long checksum = 0, elapsed = 0L;
        Runtime runtime = Runtime.getRuntime();
        long heapBefore = runtime.totalMemory() - runtime.freeMemory();
        long gcBefore = gcCount(), gcTimeBefore = gcMillis();
        int index = 0;
        for (int i = 0; i < repeats; i++) {
            ExecutionEngine engine = new ExecutionEngine(mode);
            long start = System.nanoTime();
            for (ExecutionEngine.Event event : events) {
                if (timed) {
                    long eventStart = System.nanoTime();
                    String result = engine.apply(event);
                    times[index++] = Math.max(1, System.nanoTime() - eventStart);
                    checksum += result.hashCode();
                } else {
                    checksum += engine.apply(event).hashCode();
                }
            }
            elapsed += System.nanoTime() - start;
        }
        sink = checksum;
        long heapAfter = runtime.totalMemory() - runtime.freeMemory();
        if (timed) {
            Arrays.sort(times);
            System.out.printf(Locale.ROOT, "LAT\t%d\t%d\t%d\t%d\t%d%n",
                times.length, percentile(times,.50), percentile(times,.95), percentile(times,.99), checksum);
        } else {
            System.out.printf(Locale.ROOT, "RATE\t%d\t%d\t%d\t%d\t%d\t%d%n",
                (long)events.size() * repeats, Math.max(1,elapsed), heapAfter-heapBefore,
                gcCount()-gcBefore, gcMillis()-gcTimeBefore, checksum);
        }
    }
    public static void main(String[] args) throws Exception {
        String mode = args[0];
        int warmup = Integer.parseInt(args[1]), repeats = Integer.parseInt(args[2]);
        if (warmup < 1 || repeats < 1) throw new IllegalArgumentException("Positive repeats required");
        List<ExecutionEngine.Event> events = new ArrayList<>();
        try (BufferedReader reader = new BufferedReader(new InputStreamReader(System.in))) {
            for (String line; (line = reader.readLine()) != null;) {
                String[] p = line.split("\\t",-1);
                if (p.length != 4) throw new IllegalArgumentException("Invalid event");
                events.add(new ExecutionEngine.Event(p[0],p[1],p[2],Long.parseLong(p[3])));
            }
        }
        if (events.isEmpty()) throw new IllegalArgumentException("Empty event stream");
        // Warm both measurement paths. Reset engine state on each traversal.
        run(events,mode,warmup,false);
        run(events,mode,warmup,true);
        // Output only the final two records is consumed by Python.
        run(events,mode,repeats,false);
        run(events,mode,repeats,true);
    }
}
