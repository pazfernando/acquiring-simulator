package com.acquiring.simulator.adapter.aws;

import com.acquiring.simulator.config.SimulatorProperties.*;
import com.acquiring.simulator.console.ConsoleHistoryMandateRegistry;
import com.acquiring.simulator.console.ConsolePrincipal;
import com.acquiring.simulator.domain.model.*;
import java.util.List;

/** Scope of an already authenticated TEST presenter. Owner coordinates are not credentials. */
record HostedDemoMandates(String issuer, String subject, Purpose purpose) implements ConsoleHistoryMandateRegistry {
    enum Purpose { HTTP, OBSERVATION }
    static final String PRESENTER = "acq-test-console-demo";
    static final Mandate OWNER = new Mandate("test-pos-a", 1,
            "ACQ-SIM-001", "MERCH-SIM-001", "TERM-SIM-001");
    static Profile profile() { return PROFILE; }
    private static final Profile PROFILE = new Profile(
            List.of(new AcquirerFixture(OWNER.acquirerRef(), List.of(Route.DOMESTIC, Route.INTERNATIONAL))),
            List.of(new MerchantFixture(OWNER.merchantRef(), OWNER.acquirerRef())),
            List.of(new TerminalFixture(OWNER.terminalRef(), OWNER.merchantRef())),
            List.of(new CredentialRange("SIM-APP-", CredentialDecision.APPROVE, Route.DOMESTIC),
                    new CredentialRange("SIM-DEC-", CredentialDecision.DECLINE, Route.DOMESTIC),
                    new CredentialRange("SIM-TMO-", CredentialDecision.TIMEOUT, Route.DOMESTIC)));

    @Override public boolean supportsTerminalOwnership() { return true; }

    @Override public Mandate currentMandate(ConsolePrincipal principal, String environment) {
        if (principal == null || !"test".equals(environment) || !PRESENTER.equals(subject)
                || !subject.equals(principal.subject()) || !"console-demo".equals(principal.authorizedParty())
                || issuer == null || !issuer.matches("https://[a-z0-9.-]+/realms/acq-test")
                || !issuer.equals(principal.issuer())) return null;
        boolean http = principal.scopes().contains("console.demo");
        boolean ws = principal.scopes().contains("ws.observe");
        if (purpose == Purpose.HTTP && http && !ws && "acq-test-console".equals(principal.audience())) return OWNER;
        if (purpose == Purpose.OBSERVATION && ws && !http && "acq-test-observation".equals(principal.audience())) return OWNER;
        return null;
    }
}
