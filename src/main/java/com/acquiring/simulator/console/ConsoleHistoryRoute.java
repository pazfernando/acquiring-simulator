package com.acquiring.simulator.console;

import com.acquiring.simulator.console.ConsoleHistoryMandateRegistry.Mandate;
import com.acquiring.simulator.domain.event.EventContext;
import com.acquiring.simulator.domain.event.EventHead;
import com.acquiring.simulator.domain.event.EventTableKeys;
import com.acquiring.simulator.domain.event.RecordedEvent;
import com.acquiring.simulator.domain.port.EventHistoryReader;
import com.acquiring.simulator.domain.port.EventStore;
import com.fasterxml.jackson.databind.ObjectMapper;
import java.nio.charset.StandardCharsets;
import java.time.Clock;
import java.time.Instant;
import java.time.Duration;
import java.util.HashSet;
import java.util.HexFormat;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.ArrayList;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Objects;

/**
 * Read-only HTTP history route: {@code GET /console/v1/transactions/{id}/events}.
 *
 * <p>It reads the existing functional event source only. There is no append, no projection, no
 * transaction creation, no TTL or compaction, no WebSocket dependency and no payment gateway or
 * dispatch port in its construction: a page is observation, never payment authority.</p>
 *
 * <p>Each GET uses its own strong head and retention boundaries.</p>
 *
 * <h2>Re-authentication</h2>
 * <p>The route authenticates and resolves the current mandate before the store read and again after
 * it, before any payload is disclosed. A token that expires during the read is refused with
 * {@code 401}; an unavailable registry is {@code 503} with no page payload.</p>
 *
 * <h2>Coverage</h2>
 * <p>{@code expiredRanges} reports the retained prefix that is logically expired ({@code 1..F-1}).
 * A missing retained row is a {@code gapRanges} hole that halts {@code coveredThrough} and ends the
 * page; the route never skips a hole and never infers completeness.</p>
 */
public final class ConsoleHistoryRoute {

    /** Route method. */
    public static final String METHOD = "GET";

    /** Route path prefix. */
    public static final String PATH_PREFIX = "/console/v1/transactions/";

    /** Route path suffix. */
    public static final String PATH_SUFFIX = "/events";

    /** Maximum events in one page (D-6). */
    public static final int MAX_EVENTS_PER_PAGE = 100;

    /** Maximum bytes in one page (D-6). */
    public static final int MAX_PAGE_BYTES = 256 * 1024;

    private static final ObjectMapper JSON = new ObjectMapper();

    private final ConsoleAuthorizer authorizer;
    private final ConsoleHistoryMandateRegistry contexts;
    private final java.util.function.Function<EventContext, java.util.Optional<EventHead>> heads;
    private final EventHistoryReader reader;
    private final String environment;
    private final Clock clock;

    public ConsoleHistoryRoute(ConsoleAuthorizer authorizer, ConsoleHistoryMandateRegistry contexts,
            EventStore store, EventHistoryReader reader, String environment, Clock clock) {
        this(authorizer, contexts, Objects.requireNonNull(store, "event store head")::head,
                reader, environment, clock);
    }

    public ConsoleHistoryRoute(ConsoleAuthorizer authorizer, ConsoleHistoryMandateRegistry contexts,
            java.util.function.Function<EventContext, java.util.Optional<EventHead>> heads,
            EventHistoryReader reader, String environment, Clock clock) {
        this.authorizer = Objects.requireNonNull(authorizer,
                "a history route requires the token authorizer seam");
        this.contexts = Objects.requireNonNull(contexts,
                "a history route requires the trusted context registry seam");
        this.heads = Objects.requireNonNull(heads, "a history route requires the event store head");
        this.reader = Objects.requireNonNull(reader, "a history route requires the event reader");
        if (environment == null || environment.isBlank()) {
            throw new IllegalArgumentException(
                    "history route requires the trusted deployment environment");
        }
        this.environment = environment;
        this.clock = Objects.requireNonNull(clock, "clock");
    }

    /** Handle one history request. */
    public ConsoleHttpResponse handle(ConsoleHttpRequest request) {
        Objects.requireNonNull(request, "request");
        String transactionId = transactionIdOf(request.path());
        if (transactionId == null) {
            return ConsoleHttpResponse.empty(404);
        }
        if (!METHOD.equals(request.method())) {
            return ConsoleHttpResponse.empty(405);
        }

        Instant now = clock.instant();
        ConsolePrincipal principal;
        try {
            principal = authenticate(request, now);
        } catch (ConsoleAuthenticationException refused) {
            return error(401, "UNAUTHENTICATED", null);
        }

        if (expired(principal, clock.instant())) return error(401, "UNAUTHENTICATED", null);
        ConsoleHttpResponse result = readAuthorized(request, transactionId, principal, now);
        // Even a denial or outage can block past the verified login deadline.
        return expired(principal, clock.instant()) ? error(401, "UNAUTHENTICATED", null) : result;
    }

    private ConsoleHttpResponse readAuthorized(ConsoleHttpRequest request, String transactionId,
            ConsolePrincipal principal, Instant now) {
        ConsoleHistoryQuery query;
        try {
            query = queryOf(request);
        } catch (InvalidRequest invalid) {
            // C-3.1: a syntactically unusable pagination form is 400 INVALID_CURSOR, null action.
            // This step is before mandate resolution and any store read.
            return error(400, "INVALID_CURSOR", null);
        }

        Mandate mandate;
        try {
            mandate = requireMandate(principal);
        } catch (RegistryUnavailable unavailable) {
            return error(503, "AUTHORIZATION_UNAVAILABLE", null);
        }
        if (mandate == null || (mandate.terminalRef() != null && !contexts.supportsTerminalOwnership())) {
            return error(403, "CONTEXT_DENIED", null);
        }

        try {
            EventContext context = contextOf(mandate, transactionId);
            Page response;
            try {
                response = page(context, query, now, mandate, principal);
            } finally {
                reauthenticateAfterRead(request, principal, mandate);
            }
            if (!clock.instant().isBefore(response.expiresAt())) {
                return error(410, "RESYNC_REQUIRED", "RESYNC_REQUIRED");
            }
            return ConsoleHttpResponse.json(200, response.json());
        } catch (HistoryRefusal refusal) {
            return refusal.response();
        }
    }

    private record Page(String json, Instant expiresAt) { }

    private void requireLive(ConsolePrincipal principal) {
        if (expired(principal, clock.instant())) throw new HistoryRefusal(error(401, "UNAUTHENTICATED", null));
    }

    private Page page(EventContext context, ConsoleHistoryQuery query, Instant started, Mandate mandate,
            ConsolePrincipal principal) {
        requireLive(principal);
        EventHead head = requireHead(context);
        if (!mandate.owns(head)) throw new HistoryRefusal(error(403, "CONTEXT_DENIED", null));
        if (head == null) throw new HistoryRefusal(error(404, "NOT_FOUND", null));
        if (query.afterSequence() > head.lastSequence()) throw new HistoryRefusal(error(400, "INVALID_CURSOR", null));
        long start = Math.max(query.afterSequence(), head.firstRetainedSequence() - 1);
        requireLive(principal);
        List<RecordedEvent> rows = start == head.lastSequence() ? List.of()
                : readRange(context, start, head.lastSequence(), query.limit());
        requireLive(principal);
        EventHead current = requireHead(context);
        if (!mandate.owns(current)) throw new HistoryRefusal(error(403, "CONTEXT_DENIED", null));
        if (current == null) throw new HistoryRefusal(error(404, "NOT_FOUND", null));
        if (current.expiryRevision() != head.expiryRevision()
                || current.firstRetainedSequence() != head.firstRetainedSequence()
                || current.lastSequence() < head.lastSequence()) {
            throw new HistoryRefusal(error(410, "RESYNC_REQUIRED", "RESYNC_REQUIRED"));
        }
        long covered = start;
        int limit = query.limit();
        Instant expiresAt = Instant.MAX;
        List<String> entries = new ArrayList<>();
        List<long[]> gaps = new ArrayList<>();
        List<long[]> expired = new ArrayList<>();
        if (head.firstRetainedSequence() > 1) {
            expired.add(new long[] {1, head.firstRetainedSequence() - 1});
        }
        var identities = new HashSet<List<String>>();
        var bySequence = new java.util.TreeMap<Long, RecordedEvent>();
        long conflict = Long.MAX_VALUE;
        for (RecordedEvent row : rows) {
            var previous = bySequence.putIfAbsent(row.sourceSequence(), row);
            if (previous != null && !previous.equals(row)) {
                conflict = Math.min(conflict, row.sourceSequence());
            }
        }
        int bytes = 0;
        boolean bounded = false;
        for (RecordedEvent row : bySequence.values()) {
            long sequence = row.sourceSequence();
            if (sequence > head.lastSequence() || entries.size() == limit) break;
            if (sequence <= start) continue;
            if (sequence == conflict || sequence != covered + 1) {
                gaps.add(new long[] {covered + 1, Math.max(covered + 1, sequence - 1)});
                break;
            }
            Instant expiry;
            try {
                expiry = Instant.parse(row.wrapper().collectedAt()).plus(Duration.ofDays(7));
                if (!expiry.isAfter(started)) {
                    if (!expired.isEmpty() && expired.getLast()[1] == covered) {
                        expired.getLast()[1] = sequence;
                    } else {
                        expired.add(new long[] {sequence, sequence});
                    }
                    covered = sequence;
                    continue;
                }
                var event = JSON.readTree(row.canonicalJson());
                if (mandate.terminalRef() != null && !mandate.terminalRef().equals(event.path("terminalRef").textValue())) {
                    throw new HistoryRefusal(error(403, "CONTEXT_DENIED", null));
                }
                if (!context.transactionId().equals(event.path("transactionId").textValue())
                        || !context.merchantRef().equals(event.path("merchantRef").textValue())
                        || !context.acquirerRef().equals(event.path("acquirerRef").textValue())
                        || !event.path("producerId").isTextual() || !event.path("eventId").isTextual()
                        || !payloadHash(row.canonicalJson()).equals(row.wrapper().eventSha256())
                        || !identities.add(List.of(event.path("producerId").asText(), event.path("eventId").asText()))) {
                    gaps.add(new long[] {sequence, sequence});
                    break;
                }
            } catch (java.io.IOException | java.time.DateTimeException malformed) {
                gaps.add(new long[] {sequence, sequence});
                break;
            }
            String value = entry(context, row);
            bytes += value.getBytes(StandardCharsets.UTF_8).length + 1;
            if (bytes > MAX_PAGE_BYTES) {
                bounded = true;
                break;
            }
            if (expiry.isBefore(expiresAt)) expiresAt = expiry;
            entries.add(value);
            covered = sequence;
        }
        if (!bounded && gaps.isEmpty() && rows.size() < limit && covered < head.lastSequence()) {
            gaps.add(new long[] {covered + 1, head.lastSequence()});
        }
        // Count the complete UTF-8 envelope, including ranges, before disclosure.
        String json = render(context, head, entries, covered, expired, gaps);
        while (json.getBytes(StandardCharsets.UTF_8).length > MAX_PAGE_BYTES) {
            entries.removeLast();
            while (!expired.isEmpty() && expired.getLast()[1] == covered) {
                covered = expired.removeLast()[0] - 1;
            }
            covered--;
            json = render(context, head, entries, covered, expired, List.of());
        }
        return new Page(json, expiresAt);
    }

    static String payloadHash(String payload) {
        try {
            var digest = MessageDigest.getInstance("SHA-256");
            return HexFormat.of().formatHex(digest.digest(payload.getBytes(StandardCharsets.UTF_8)));
        } catch (NoSuchAlgorithmException unavailable) {
            throw new IllegalStateException(unavailable);
        }
    }

    private static String entry(EventContext context, RecordedEvent row) {
        StringBuilder json = new StringBuilder(row.canonicalJson().length() + 256);
        json.append('{');
        stringField(json, "eventKey", "ENV:" + context.environment()
                + "/" + context.acquirerRef()
                + "/" + context.merchantRef()
                + "/" + context.transactionId()
                + "/" + EventTableKeys.eventSortKey(row.sourceSequence()));
        json.append(',');
        stringField(json, "deliveryClass", row.wrapper().deliveryClass().name());
        json.append(",\"event\":").append(row.canonicalJson());
        json.append(',');
        stringField(json, "eventSha256", row.wrapper().eventSha256());
        json.append(',');
        numberField(json, "journalVersion", row.wrapper().journalVersion());
        json.append(',');
        numberField(json, "sourceSequence", row.wrapper().sourceSequence());
        json.append(',');
        stringField(json, "committedAt", row.wrapper().committedAt());
        json.append(',');
        stringField(json, "collectedAt", row.wrapper().collectedAt());
        json.append(',');
        stringField(json, "storedAt", row.wrapper().storedAt());
        json.append(',');
        stringField(json, "stateAfter", row.wrapper().stateAfter());
        return json.append('}').toString();
    }

    private static String render(EventContext context, EventHead head, List<String> entries,
            long coveredThrough, List<long[]> expired, List<long[]> gapRanges) {
        boolean complete = coveredThrough == head.lastSequence() && gapRanges.isEmpty();
        boolean retentionTruncated = !expired.isEmpty();
        StringBuilder json = new StringBuilder(512);
        json.append("{\"version\":1,\"transactionId\":");
        quote(json, context.transactionId());
        json.append(",\"snapshotHead\":").append(head.lastSequence());
        json.append(",\"expiryRevision\":").append(head.expiryRevision());
        json.append(",\"firstRetainedSequence\":").append(head.firstRetainedSequence());
        json.append(",\"events\":[");
        json.append(String.join(",", entries));
        json.append(']');
        json.append(",\"coveredThrough\":").append(coveredThrough);
        json.append(",\"expiredRanges\":");
        ranges(json, expired);
        json.append(",\"gapRanges\":");
        ranges(json, gapRanges);
        json.append(",\"completeThroughSnapshot\":").append(complete);
        json.append(",\"retentionTruncated\":").append(retentionTruncated);
        return json.append('}').toString();
    }

    private static void ranges(StringBuilder json, List<long[]> ranges) {
        json.append('[');
        for (int i = 0; i < ranges.size(); i++) {
            if (i > 0) {
                json.append(',');
            }
            long[] range = ranges.get(i);
            json.append('[').append(range[0]).append(',').append(range[1]).append(']');
        }
        json.append(']');
    }

    private static void stringField(StringBuilder json, String name, String value) {
        quote(json, name);
        json.append(':');
        if (value == null) {
            json.append("null");
        } else {
            quote(json, value);
        }
    }

    private static void numberField(StringBuilder json, String name, Long value) {
        quote(json, name);
        json.append(':');
        if (value == null) {
            json.append("null");
        } else {
            json.append(value.longValue());
        }
    }

    private static void numberField(StringBuilder json, String name, long value) {
        quote(json, name);
        json.append(':').append(value);
    }

    private static void quote(StringBuilder json, String value) {
        json.append('"');
        for (int i = 0; i < value.length(); i++) {
            char c = value.charAt(i);
            switch (c) {
                case '"' -> json.append("\\\"");
                case '\\' -> json.append("\\\\");
                case '\b' -> json.append("\\b");
                case '\f' -> json.append("\\f");
                case '\n' -> json.append("\\n");
                case '\r' -> json.append("\\r");
                case '\t' -> json.append("\\t");
                default -> {
                    if (c < 0x20) {
                        json.append(String.format(Locale.ROOT, "\\u%04x", (int) c));
                    } else {
                        json.append(c);
                    }
                }
            }
        }
        json.append('"');
    }

    // ------------------------------------------------------------------ collaborators

    /** Exactly one credential is accepted; a duplicated header is refused as unauthenticated. */
    private ConsolePrincipal authenticate(ConsoleHttpRequest request, Instant now) {
        List<String> values = request.headerValues("Authorization");
        if (values.size() > 1) {
            throw new ConsoleAuthenticationException(
                    ConsoleAuthenticationException.Reason.MISSING_TOKEN);
        }
        return authorizer.authorize(values.isEmpty() ? null : values.get(0), now);
    }

    private Mandate requireMandate(ConsolePrincipal principal) {
        try {
            return contexts.currentMandate(principal.identity(), environment);
        } catch (RuntimeException registryFailure) {
            throw new RegistryUnavailable();
        }
    }

    private static boolean expired(ConsolePrincipal login, Instant now) {
        return login.expiresAt() == null || !now.isBefore(login.expiresAt());
    }

    private void reauthenticateAfterRead(ConsoleHttpRequest request, ConsolePrincipal before,
            Mandate mandate) {
        requireLive(before);
        Instant now = clock.instant();
        ConsolePrincipal after;
        try {
            after = authenticate(request, now);
        } catch (ConsoleAuthenticationException refused) {
            throw new HistoryRefusal(error(401, "UNAUTHENTICATED", null));
        }
        if (!before.expiresAt().equals(after.expiresAt())
                || !after.issuer().equals(before.issuer())
                || !after.subject().equals(before.subject())
                || !after.authorizedParty().equals(before.authorizedParty())
                || !after.audience().equals(before.audience())) {
            throw new HistoryRefusal(error(401, "UNAUTHENTICATED", null));
        }
        requireLive(before);
        Mandate mandateAfter;
        try {
            mandateAfter = requireMandate(after);
        } catch (RegistryUnavailable unavailable) {
            throw new HistoryRefusal(error(503, "AUTHORIZATION_UNAVAILABLE", null));
        }
        if (mandateAfter == null || !sameScope(mandateAfter, mandate)) {
            throw new HistoryRefusal(error(403, "CONTEXT_DENIED", null));
        }
        if (!mandateAfter.equals(mandate)) {
            throw new HistoryRefusal(error(410, "RESYNC_REQUIRED", "RESYNC_REQUIRED"));
        }
    }

    private static boolean sameScope(Mandate left, Mandate right) {
        return left.acquirerRef().equals(right.acquirerRef())
                && left.merchantRef().equals(right.merchantRef())
                && Objects.equals(left.terminalRef(), right.terminalRef());
    }

    private EventHead requireHead(EventContext context) {
        try {
            EventHead head = heads.apply(context).orElse(null);
            if (head != null && (!context.equals(head.context()) || head.lastSequence() < 0
                    || head.firstRetainedSequence() < 1 || head.firstRetainedSequence() > head.lastSequence() + 1)) {
                throw new IllegalStateException("inconsistent event head");
            }
            return head;
        } catch (RuntimeException unavailable) {
            throw new HistoryRefusal(error(503, "AUTHORIZATION_UNAVAILABLE", null));
        }
    }

    private List<RecordedEvent> readRange(EventContext context, long afterSequence, long through, int limit) {
        try {
            return reader.readRange(context, afterSequence, through, limit);
        } catch (RuntimeException unavailable) {
            throw new HistoryRefusal(error(503, "AUTHORIZATION_UNAVAILABLE", null));
        }
    }

    private EventContext contextOf(Mandate mandate, String transactionId) {
        try {
            return new EventContext(environment, mandate.acquirerRef(), mandate.merchantRef(),
                    transactionId);
        } catch (RuntimeException unknownTarget) {
            // An unusable identifier can only address an unknown target; disclose nothing.
            throw new HistoryRefusal(error(404, "NOT_FOUND", null));
        }
    }

    // ------------------------------------------------------------------ query and path

    private static ConsoleHistoryQuery queryOf(ConsoleHttpRequest request) {
        Map<String, List<String>> query = effectiveQuery(request);
        long after = 0;
        int limit = 50;
        for (var parameter : query.entrySet()) {
            if (parameter.getValue().size() != 1) throw new InvalidRequest();
            String value = parameter.getValue().getFirst();
            switch (parameter.getKey()) {
                case "after" -> {
                    if (!value.matches("[0-9]{1,12}")) throw new InvalidRequest();
                    after = Long.parseLong(value);
                }
                case "limit" -> {
                    if (!value.matches("0*([1-9][0-9]?|100)")) throw new InvalidRequest();
                    limit = Integer.parseInt(value);
                }
                default -> throw new InvalidRequest();
            }
        }
        return new ConsoleHistoryQuery(after, limit);
    }

    /**
     * Prefer the explicit query map. When a transport hands the raw target as
     * {@code path?query}, parse it defensively; no percent-decoding ambiguity is accepted.
     */
    private static Map<String, List<String>> effectiveQuery(ConsoleHttpRequest request) {
        if (!request.query().isEmpty()) {
            return request.query();
        }
        String path = request.path();
        int question = path.indexOf('?');
        if (question < 0) {
            return Map.of();
        }
        String raw = path.substring(question + 1);
        if (raw.isEmpty() || raw.length() > 4096) {
            throw new InvalidRequest();
        }
        java.util.LinkedHashMap<String, List<String>> parsed = new java.util.LinkedHashMap<>();
        for (String pair : raw.split("&", -1)) {
            if (pair.isEmpty()) {
                throw new InvalidRequest();
            }
            int equals = pair.indexOf('=');
            String name = equals < 0 ? pair : pair.substring(0, equals);
            String value = equals < 0 ? "" : pair.substring(equals + 1);
            parsed.computeIfAbsent(name, key -> new ArrayList<>()).add(value);
        }
        return parsed;
    }

    /** Extract the transaction id from the fixed path shape, or {@code null}. */
    public static String transactionIdOf(String path) {
        if (path == null) {
            return null;
        }
        String rawPath = path;
        int question = rawPath.indexOf('?');
        if (question >= 0) {
            rawPath = rawPath.substring(0, question);
        }
        if (!rawPath.startsWith(PATH_PREFIX) || !rawPath.endsWith(PATH_SUFFIX)) {
            return null;
        }
        String id = rawPath.substring(PATH_PREFIX.length(),
                rawPath.length() - PATH_SUFFIX.length());
        if (id.isEmpty() || id.indexOf('/') >= 0) {
            return null;
        }
        return id;
    }

    // ------------------------------------------------------------------ response shapes

    private static ConsoleHttpResponse error(int status, String code, String action) {
        StringBuilder json = new StringBuilder(80)
                .append("{\"version\":1,\"error\":");
        quote(json, code);
        json.append(",\"action\":");
        if (action == null) {
            json.append("null");
        } else {
            quote(json, action);
        }
        return ConsoleHttpResponse.json(status, json.append('}').toString());
    }

    // ------------------------------------------------------------------ internal types

    private static final class HistoryRefusal extends RuntimeException {
        private final ConsoleHttpResponse response;

        private HistoryRefusal(ConsoleHttpResponse response) {
            super("history request refused", null, false, false);
            this.response = response;
        }

        private ConsoleHttpResponse response() {
            return response;
        }
    }

    private static final class RegistryUnavailable extends RuntimeException {
        private RegistryUnavailable() {
            super("authorization registry unavailable", null, false, false);
        }
    }

    private static final class InvalidRequest extends RuntimeException {
        private InvalidRequest() {
            super("invalid history query", null, false, false);
        }
    }
}
