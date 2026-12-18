package com.acquiring.simulator.domain.event;

/**
 * HEAD row of one event partition (observation contract O2a). It is technical ordering/retention
 * metadata, never a second copy of an event and never financial authority.
 */
public record EventHead(
        EventContext context,
        long lastSequence,
        long firstRetainedSequence,
        long expiryRevision,
        String latestKnownBusinessVersion,
        String lastCollectedAt,
        String ownerTerminal, String ownerMandate, long ownerGeneration) {
    public EventHead(EventContext context, long last, long first, long revision, String version, String at) {
        this(context, last, first, revision, version, at, null, null, 0);
    }
}
