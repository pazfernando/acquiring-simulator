package com.acquiring.simulator.console;

import com.acquiring.simulator.console.ConsoleHistoryCursorCodec.Binding;
import java.time.Instant;

/** Server-side read-pass authority, independent of socket and payment state. */
public interface HistoryReadPassStore {
    enum Status { ACTIVE, UNKNOWN, RETIRED }

    final class Unavailable extends RuntimeException {
        public Unavailable(Throwable cause) {
            super("history read-pass store unavailable", cause);
        }
    }

    boolean register(Binding binding, Instant now);

    Status status(Binding binding, Instant now);

    void retire(Binding binding);
}
