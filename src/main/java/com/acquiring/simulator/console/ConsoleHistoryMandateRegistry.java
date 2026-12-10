package com.acquiring.simulator.console;

/** Current, versioned history authority for a verified identity in a trusted environment. */
@FunctionalInterface
public interface ConsoleHistoryMandateRegistry {

    /**
     * Resolve current authority without a stale fallback. Return null for no mandate; throw if
     * resolution is unavailable. The registry must version authority changes and never reuse a
     * retired identity/version pair.
     */
    Mandate currentMandate(ConsolePrincipal principal, String environment);

    /** A null terminalRef explicitly grants merchant scope; it never means unknown scope. */
    record Mandate(String registryMandateId, long registryVersion, String acquirerRef,
            String merchantRef, String terminalRef) {

        public Mandate {
            requireText(registryMandateId);
            requireText(acquirerRef);
            requireText(merchantRef);
            if (registryVersion < 0 || (terminalRef != null && terminalRef.isBlank())) {
                throw new IllegalArgumentException("invalid history mandate version or terminal");
            }
        }

        private static void requireText(String value) {
            if (value == null || value.isBlank()) {
                throw new IllegalArgumentException("missing history mandate identity or scope");
            }
        }
    }
}
