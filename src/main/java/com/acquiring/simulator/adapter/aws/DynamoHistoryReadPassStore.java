package com.acquiring.simulator.adapter.aws;

import com.acquiring.simulator.console.ConsoleHistoryCursorCodec.Binding;
import com.acquiring.simulator.console.HistoryReadPassStore;
import java.time.Instant;
import java.util.List;
import java.util.Map;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;
import software.amazon.awssdk.services.dynamodb.model.ConditionalCheckFailedException;
import software.amazon.awssdk.core.exception.SdkException;

/** Shared state for continuations arriving at different console Lambda instances. */
final class DynamoHistoryReadPassStore implements HistoryReadPassStore {
    private final DynamoDbClient db;
    private final String table;
    private final String ttlAttribute;

    DynamoHistoryReadPassStore(DynamoDbClient db, String table, String ttlAttribute) {
        this.db = db;
        this.table = table;
        if (!ttlAttribute.matches("[A-Za-z][A-Za-z0-9_]{0,63}")
                || List.of("pk", "sk", "binding", "retired").contains(ttlAttribute)) {
            throw new IllegalArgumentException("invalid history read-pass TTL attribute");
        }
        this.ttlAttribute = ttlAttribute;
    }

    @Override
    public boolean register(Binding binding, Instant now) {
        if (!now.isBefore(binding.expiresAt())) {
            return false;
        }
        try {
            db.putItem(b -> b.tableName(table).item(Map.of(
                    "pk", text(partition(binding)), "sk", text(binding.generation()),
                    "binding", identity(binding), "retired", AttributeValue.fromBool(false),
                    ttlAttribute, AttributeValue.fromN("" + binding.expiresAt().getEpochSecond())))
                    .conditionExpression("attribute_not_exists(pk)"));
            return true;
        } catch (ConditionalCheckFailedException duplicate) {
            return false;
        } catch (SdkException unavailable) {
            throw new Unavailable(unavailable);
        }
    }

    @Override
    public Status status(Binding binding, Instant now) {
        Map<String, AttributeValue> item;
        try {
            item = db.getItem(b -> b.tableName(table).key(key(binding)).consistentRead(true)).item();
        } catch (SdkException unavailable) {
            throw new Unavailable(unavailable);
        }
        if (!identity(binding).equals(item.get("binding"))) {
            return Status.UNKNOWN;
        }
        return AttributeValue.fromBool(false).equals(item.get("retired"))
                && now.isBefore(binding.expiresAt())
                ? Status.ACTIVE : Status.RETIRED;
    }

    @Override
    public void retire(Binding binding) {
        try {
            db.updateItem(b -> b.tableName(table).key(key(binding))
                    .conditionExpression("binding = :expected")
                    .updateExpression("SET retired = :retired")
                    .expressionAttributeValues(Map.of(":expected", identity(binding),
                            ":retired", AttributeValue.fromBool(true))));
        } catch (ConditionalCheckFailedException missingOrForeign) {
            // Missing or differently bound generations are already unusable by this caller.
        } catch (SdkException unavailable) {
            throw new Unavailable(unavailable);
        }
    }

    private static AttributeValue identity(Binding b) {
        return text(WireJson.write(List.of(b.issuer(), b.subject(), b.authorizedParty(),
                b.audience(), b.environment(), b.mandate(), b.transactionId(), b.snapshotHead(),
                b.expiryRevision(), b.firstRetainedSequence(), b.expiresAt())));
    }

    private static Map<String, AttributeValue> key(Binding b) {
        return Map.of("pk", text(partition(b)), "sk", text(b.generation()));
    }

    private static String partition(Binding b) {
        return "READPASS#" + b.environment();
    }

    private static AttributeValue text(String value) {
        return AttributeValue.fromS(value);
    }
}
