package com.acquiring.simulator.domain.event;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatCode;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import java.nio.charset.StandardCharsets;
import java.util.Base64;
import org.junit.jupiter.api.Test;

class EventSanitizerTest {

    @Test void ordinaryReferencesAreAdmitted() {
        assertThatCode(() -> EventSanitizer.requireSafe("transactionId", "AUTH-001")).doesNotThrowAnyException();
        assertThatCode(() -> EventSanitizer.requireSafe("evidenceRef", "journal/AUTH-001/v3"))
                .doesNotThrowAnyException();
    }

    @Test void compactJwtIsRejectedWithoutEchoingTheToken() {
        String token = compactJwt();

        assertThatThrownBy(() -> EventSanitizer.requireSafe("reason", token))
                .isInstanceOfSatisfying(EventValidationException.class, e -> {
                    assertThat(e.violation()).isEqualTo(EventViolation.PROHIBITED_CONTENT);
                    assertThat(e.getMessage()).doesNotContain(token);
                });
    }

    @Test void bearerCredentialAndPemMaterialAreRejected() {
        assertThatThrownBy(() -> EventSanitizer.requireSafe("reason", "Bearer abcdef123456"))
                .isInstanceOfSatisfying(EventValidationException.class,
                        e -> assertThat(e.violation()).isEqualTo(EventViolation.PROHIBITED_CONTENT));
        assertThatThrownBy(() -> EventSanitizer.requireSafe("reason", "-----BEGIN PRIVATE KEY-----"))
                .isInstanceOfSatisfying(EventValidationException.class,
                        e -> assertThat(e.violation()).isEqualTo(EventViolation.PROHIBITED_CONTENT));
    }

    @Test void panShapedDigitRunIsRejected() {
        assertThatThrownBy(() -> EventSanitizer.requireSafe("evidenceRef", "4111111111111111"))
                .isInstanceOfSatisfying(EventValidationException.class,
                        e -> assertThat(e.violation()).isEqualTo(EventViolation.PROHIBITED_CONTENT));
    }

    /**
     * Builds a compact JWT-shaped value at runtime, so the source carries no credential-shaped
     * literal for a secret scanner to match. The shape is exactly what the sanitizer must reject.
     */
    private static String compactJwt() {
        Base64.Encoder encoder = Base64.getUrlEncoder().withoutPadding();
        String header = encoder.encodeToString(
                "{\"alg\":\"HS256\"}".getBytes(StandardCharsets.UTF_8));
        String payload = encoder.encodeToString(
                "{\"sub\":\"DEMO-USER\"}".getBytes(StandardCharsets.UTF_8));
        return header + "." + payload + "." + "signature";
    }

    @Test void pinBlockWordingIsRejected() {
        assertThatThrownBy(() -> EventSanitizer.requireSafe("reason", "pin block captured"))
                .isInstanceOfSatisfying(EventValidationException.class,
                        e -> assertThat(e.violation()).isEqualTo(EventViolation.PROHIBITED_CONTENT));
    }

    @Test void controlCharactersAndNonAsciiTextAreRejected() {
        assertThatThrownBy(() -> EventSanitizer.requireSafe("reason", "line\nbreak"))
                .isInstanceOfSatisfying(EventValidationException.class,
                        e -> assertThat(e.violation()).isEqualTo(EventViolation.PROHIBITED_CONTENT));
        assertThatThrownBy(() -> EventSanitizer.requireSafe("reason", "aprobadó"))
                .isInstanceOfSatisfying(EventValidationException.class,
                        e -> assertThat(e.violation()).isEqualTo(EventViolation.PROHIBITED_CONTENT));
    }
}
