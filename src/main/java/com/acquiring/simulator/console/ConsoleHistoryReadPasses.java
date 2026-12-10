package com.acquiring.simulator.console;

import com.acquiring.simulator.console.ConsoleHistoryCursorCodec.Binding;
import com.acquiring.simulator.console.ConsoleHistoryMandateRegistry.Mandate;
import java.time.Instant;
import java.util.HashMap;
import java.util.Map;

/** Bounded, process-local state for HTTP-only history continuations. */
final class ConsoleHistoryReadPasses {

    private static final int MAX_LOCAL_PASSES = 1024;
    private final Map<String, Entry> passes = new HashMap<>();

    synchronized boolean register(Binding binding, Instant now) {
        passes.values().removeIf(entry -> !now.isBefore(entry.pass().expiresAt()));
        if (passes.size() >= MAX_LOCAL_PASSES || !now.isBefore(binding.expiresAt())) {
            return false;
        }
        return passes.putIfAbsent(binding.generation(), new Entry(Pass.from(binding), false)) == null;
    }

    synchronized Status status(Binding binding, Instant now) {
        Entry entry = passes.get(binding.generation());
        if (entry == null || !entry.pass().equals(Pass.from(binding))) {
            return Status.UNKNOWN;
        }
        return entry.retired() || !now.isBefore(entry.pass().expiresAt())
                ? Status.RETIRED : Status.ACTIVE;
    }

    synchronized void retire(Binding binding) {
        Entry entry = passes.get(binding.generation());
        if (entry != null && !entry.retired() && entry.pass().equals(Pass.from(binding))) {
            passes.put(binding.generation(), new Entry(entry.pass(), true));
        }
    }

    enum Status {
        ACTIVE, UNKNOWN, RETIRED
    }

    private record Entry(Pass pass, boolean retired) {
    }

    /** The immutable part of the pass; cursor position and counters can move within it. */
    private record Pass(String issuer, String subject, String authorizedParty, String audience,
            String environment, Mandate mandate, String transactionId, long snapshotHead,
            long expiryRevision, long firstRetainedSequence, Instant expiresAt) {

        private static Pass from(Binding binding) {
            return new Pass(binding.issuer(), binding.subject(), binding.authorizedParty(),
                    binding.audience(), binding.environment(), binding.mandate(),
                    binding.transactionId(), binding.snapshotHead(), binding.expiryRevision(),
                    binding.firstRetainedSequence(), binding.expiresAt());
        }
    }
}
