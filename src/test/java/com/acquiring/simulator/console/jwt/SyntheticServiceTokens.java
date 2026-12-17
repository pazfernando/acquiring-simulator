package com.acquiring.simulator.console.jwt;

import com.acquiring.simulator.console.ConsoleAuthorizer;
import java.net.URI;
import java.time.Clock;
import java.util.Map;
import java.util.Set;

/** Local issuer for the two protected TEST Lambda stream entry points. */
public record SyntheticServiceTokens(String issuer, Clock clock, String consoleSubject, String aclSubject) {
    private TrustedIssuerConfiguration config(boolean processor) {
        String acl = "acq-test-acl", simulator = "acq-test-simulator";
        String dispatch = "console.dispatch", authorize = "sim.iso87a.authorize";
        return new TrustedIssuerConfiguration(issuer, processor ? simulator : acl,
                URI.create(issuer + "/protocol/openid-connect/certs"), processor ? aclSubject : consoleSubject,
                processor ? "svc-acl" : "svc-console", processor ? authorize : dispatch,
                processor ? dispatch : authorize, processor ? acl : simulator,
                Set.of("RS256"), TrustedIssuerConfiguration.MAXIMUM_LIFETIME);
    }

    public ConsoleAuthorizer verifier(boolean processor) {
        return ConsoleTokenComposition.bearerAccessTokenAuthorizer(config(processor),
                new JwtTestSupport.CountingJwksSource(JwtTestSupport.keySet("fixture",
                        JwtTestSupport.KEY_ONE.getPublic())), clock);
    }

    public String bearer(boolean processor, Map<String,Object> overrides, boolean forged) {
        var config = config(processor);
        var claims = JwtTestSupport.defaultClaims(clock.instant());
        claims.putAll(Map.of("iss",issuer,"aud",config.audience(),"azp",config.demoClientId(),
                "scope",config.requiredScope(),"sub",config.demoSubject(),"typ","Bearer"));
        claims.putAll(overrides);
        return "Bearer " + JwtTestSupport.token(forged ? JwtTestSupport.KEY_TWO : JwtTestSupport.KEY_ONE,
                "fixture", claims);
    }
}
