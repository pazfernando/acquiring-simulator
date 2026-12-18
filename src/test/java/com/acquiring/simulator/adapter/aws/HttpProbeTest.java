package com.acquiring.simulator.adapter.aws;
import com.acquiring.simulator.channel.*;
import com.acquiring.simulator.console.*;
import com.acquiring.simulator.domain.model.*;
import com.acquiring.simulator.domain.event.*;
import com.acquiring.simulator.config.SimulatorProperties.*;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import java.time.*;
import java.util.*;
import java.security.*;
import java.io.*;
import com.acquiring.simulator.domain.port.ClaimGateway;
import com.acquiring.simulator.domain.port.DispatchIntentGateway;
import org.junit.jupiter.api.Test;
import static org.junit.jupiter.api.Assertions.*;
import static org.mockito.Mockito.*;
class HttpProbeTest {
 static final String A="ACQ-SIM-001",M="MERCH-SIM-001",T="TERM-SIM-001",P="POS-DEMO-001",R="AUTH-abcdefabcdefabcdefabcdef",C="CORR-abcdefabcdefabcdefabcdef";
 static final String K="11111111-abcd-4abc-8abc-111111111111";
 @Test void lostReply() throws Exception { checkCase("lostReply","APP","10.00","503:NOT_CONFIRMED:PENDING:BUSINESS_JOURNAL_UNAVAILABLE"); }
 @Test void restart() throws Exception { checkCase("restart","APP","10.00","503:null:UNAVAILABLE:BUSINESS_JOURNAL_UNAVAILABLE"); }
 @Test void approval() throws Exception { checkCase("approval","APP","10.00","200:APPROVED:REPLAY:null"); }
 @Test void decline() throws Exception { checkCase("decline","DEC","10.00","200:DECLINED:REPLAY:null"); }
 @Test void active() throws Exception { checkCase("active","TMO","10.00","202:NOT_CONFIRMED:PENDING:null"); }
 @Test void deadline() throws Exception { checkCase("deadline","TMO","10.00","200:NOT_CONFIRMED:REPLAY:null"); }
 @Test void late() throws Exception { checkCase("late","APP","10.00","200:APPROVED:REPLAY:null"); }
 @Test void conflict() throws Exception { checkCase("conflict","APP","11.00","409:null:REJECTED:PAYLOAD_CONFLICT"); }
 @Test void badLink() throws Exception { checkCase("badLink","APP","10.00","400:null:REJECTED:INVALID_REFERENCE"); }
 @Test void unsent() throws Exception { checkCase("unsent","APP","10.00","503:null:NOT_DISPATCHED:RESERVED_UNSENT"); }
 @Test void riskConflict() throws Exception { checkCase("risk","APP","10.00","409:null:REJECTED:PAYLOAD_CONFLICT"); }
 @Test void retiredKey() throws Exception { checkCase("retired","APP","10.00","200:APPROVED:REPLAY:null"); }
 @Test void retiredLink() throws Exception { checkCase("oldRetired","APP","10.00","200:APPROVED:REPLAY:null"); }
 @Test void currentLink() throws Exception { checkCase("oldCurrent","APP","10.00","200:APPROVED:REPLAY:null"); }
 @Test void retiredNew() throws Exception { checkCase("new","APP","10.00","400:null:REJECTED:INVALID_INPUT"); }
 @Test void retiredRollover() throws Exception { checkCase("rollover","APP","10.00","400:null:REJECTED:INVALID_INPUT"); }
 @Test void changedFixture() throws Exception { checkCase("changed","APP","10.00","409:null:REJECTED:PAYLOAD_CONFLICT"); }
 void checkCase(String mode,String tag,String amount,String expected) throws Exception {
  var now=Instant.now();
  var sent=now.minusSeconds(mode.startsWith("old")?8*86400:mode.equals("rollover")?86400:mode.equals("active")?2:60);
  String fixture="SIM-"+tag+"-001";
  var dec=switch(tag){case "APP"->CredentialDecision.APPROVE;case "DEC"->CredentialDecision.DECLINE;default->CredentialDecision.TIMEOUT;};
  String text="""
   {"contractVersion":"1","operation":"A","correlationId":"QA-1","acquirerRef":"ACQ-SIM-001","merchantRef":"MERCH-SIM-001","terminalRef":"TERM-SIM-001","paymentRef":"POS-DEMO-001","credentialFixtureRef":"%s","amount":"%s","currency":"USD","entryMode":"simulated-contact","cvm":"simulated-verified","cryptogramPresent":true%s}
   """.formatted(mode.equals("changed")?"SIM-DEC-001":fixture,amount,
       mode.startsWith("old")?",\"priorAuthorizationId\":\""+R+"\"":mode.equals("risk")?",\"risk\":\"reject\"":
       mode.equals("badLink")?",\"priorAuthorizationId\":\"AUTH-ABSENT\"":"");
  byte[] data=text.getBytes(); var ref=ChannelRequestValidator.validate(data);
  var b=TestMandates.issue(new ConsolePrincipal("https://test.invalid","demo","console-demo","acq-test-console",Set.of("console.demo"),now.plusSeconds(240)),new ConsoleHistoryMandateRegistry.Mandate("demo",1,A,M,T),ref,data,now);
  var req=new TestRest.Request(b,data,()->{});
  var db=mock(DynamoDbClient.class);
  var retired=Set.of("retired","oldRetired","new","rollover").contains(mode);
  var profile=new Profile(List.of(new AcquirerFixture(A,List.of(Route.DOMESTIC))),List.of(new MerchantFixture(M,A)),List.of(new TerminalFixture(T,M)),List.of(new CredentialRange(retired?"SIM-DEC-":"SIM-"+tag+"-",retired?CredentialDecision.DECLINE:dec,Route.DOMESTIC)));
  var ctx=new AuthorizedContext(A,M,"console",T,Set.of(Route.DOMESTIC));
  String key=A+"|"+M+"|"+P;
  var fp=TestMandates.hash(("1000|USD|"+fixture+"|"+T+"|"+ref.entryMode().name()+"|"+ref.cvm().name()+"|true|PASS").getBytes());
  var claim=new AuthorizationRecord(R,key,A,M,P,1000,"USD",fixture,T,ref.entryMode(),ref.cvm(),true,RiskIndicator.PASS,Route.DOMESTIC,fp,1,AuthorizationState.AWAITING,DecisionSource.NONE,null,null,sent,null,null,sent.plusSeconds(86400));
  var intent=claim.withDispatch(C,sent);
  byte[] original=new SyntheticInstructionMaterializer().materialize(intent,C,sent);
  var decision=new SimulatedDecisionRequest(R,C,dec,Route.DOMESTIC,sent,Duration.ofSeconds(30));
  var pair=KeyPairGenerator.getInstance("Ed25519").generateKeyPair();
  var slot=Instant.ofEpochSecond(sent.getEpochSecond()+(mode.equals("late")?31:1));
  var carrier=TestIssuerHandler.issue(new TestIssuerHandler.Instruction(decision,Base64.getEncoder().encodeToString(original)),slot,K,body->{
   assertTrue(body.length<=4096);var s=Signature.getInstance("Ed25519");s.initSign(pair.getPrivate());s.update(body);return s.sign();});
  ProcessorEvidenceReceipt receipt=null;
  if(tag.equals("TMO")) assertNull(carrier); else {
   var bytes=Base64.getDecoder().decode(carrier.body());
   var d=new TestPurchase.Dispatch(b.mandateRef(),TestMandates.hash(original),decision);
   var cand=TestPurchase.networkEvidence(d,carrier.evidence(),bytes);
   var signed=cand.envelope().attestation();
   var peer=new C4AuthenticatedTransportContext("test",C4RelayAttestation.PRINCIPAL);
   var verified=C4EvidenceVerifier.verifyTestNetwork(cand,peer,(e,p,k)->Optional.of(new C4TrustedPrincipalKey("test","ISSUER-SIM",K,C4PrincipalRole.ISSUER_SIM,Set.of(A),pair.getPublic())));
   var binding=C4P6SignedFieldBinder.bind(verified,signed,peer,original,bytes);
   var corrupt=original.clone();corrupt[15]^=1;
   assertThrows(RuntimeException.class,()->C4P6SignedFieldBinder.bind(verified,signed,peer,corrupt,bytes));
   receipt=mode.equals("late")?LateSignedEvidenceReceiptComposer.create("journal",intent,verified,signed,binding,sent.plusSeconds(30),slot.plusMillis(200),"QA-delivery").receipt():EvidenceReceiptCriticalComposer.create("journal",intent,verified,signed,binding).receipt();
  }
  var proof=receipt;
  var row=mode.equals("unsent")?claim:proof==null?intent:intent.withOutcome(AuthorizationState.valueOf(proof.stateAfter()),DecisionSource.ISSUER,null,slot);
  long ver=mode.equals("unsent")?1L:proof==null?2L:proof.journalVersion();
  try(var config=mockStatic(AwsRuntime.AtomicConfig.class);
      var rt=mockStatic(AwsRuntime.class);
      var repos=mockConstruction(DynamoAuthorizationRepository.class,(repo,unused)->{
        if(mode.equals("restart"))when(repo.findLatestByBusinessKey(key)).thenThrow(new IllegalStateException("unreadable"));
        else if(mode.equals("lostReply")) { when(repo.findById(any())).thenThrow(new IllegalStateException("unreadable"));return; }
        else if(mode.startsWith("old")) when(repo.findLatestByBusinessKey(key)).thenThrow(new AssertionError("prior must precede head"));
        else if(!mode.equals("new")) when(repo.findLatestByBusinessKey(key)).thenReturn(Optional.of(row));
        when(repo.findById(R)).thenReturn(Optional.of(row));
        when(repo.claimCorrelation(R)).thenReturn(C);
        when(repo.readVersionEvidence(R)).thenReturn(new CommittedVersionEvidence(ver-1,ver));
        when(repo.readEvidenceReceipt("test","ISSUER-SIM",R)).thenReturn(Optional.ofNullable(proof));
      });
      var originals=mockConstruction(DynamoOriginalInstructionReader.class,(reader,unused)->{
        if(mode.equals("lostReply"))when(reader.readPersistedOriginal0100(any())).thenReturn(Optional.of(original));else when(reader.readPersistedOriginal0100(R)).thenReturn(mode.equals("unsent")?Optional.empty():Optional.of(original));
      });
      var claims=mockConstruction(DynamoClaimGateway.class,(g,x)->when(g.claim(any(),any(),any())).thenReturn(new ClaimGateway.Decision(ClaimGateway.Status.CLAIMED,new CommittedVersionEvidence(0,1L),null)));
      var dispatch=mockConstruction(DynamoDispatchIntentGateway.class,(g,x)->when(g.dispatchIntent(any(),any(),any())).thenReturn(new DispatchIntentGateway.Decision(DispatchIntentGateway.Status.COMMITTED,new CommittedVersionEvidence(1,2L),null)))) {
    rt.when(AwsRuntime::db).thenReturn(db);
    rt.when(AwsRuntime::guardedDb).thenReturn(db);
    config.when(AwsRuntime.AtomicConfig::fromEnvironment).thenReturn(
            new AwsRuntime.AtomicConfig("events","test","QA-TEST-1"));
    rt.when(()->AwsRuntime.env("JOURNAL_TABLE")).thenReturn("journal");
    rt.when(()->AwsRuntime.env("REGISTRY_TABLE")).thenReturn("registry");
    rt.when(()->AwsRuntime.env("CONSOLE_SUBJECT")).thenReturn("console");
    rt.when(()->AwsRuntime.registry(db,"CONFIG#ACTIVE",Profile.class)).thenReturn(profile);
    rt.when(()->AwsRuntime.caller("svc-console")).thenReturn(ctx);
    var grants=mock(TestMandates.class);
    var role="arn:aws:iam::123456789012:role/acq-sim-test-console-api";
    when(grants.current(eq(b.mandateRef()),any())).thenReturn(b);
    when(grants.console()).thenReturn(role);
    var path=ConsoleAuthorizationRoute.PATH;
    var rc=Map.of("apiId","abcdefghij","httpMethod","POST","resourcePath","/{proxy+}","accountId","123456789012","domainName","acl.test.invalid","stage","v1","identity",Map.of("accountId","123456789012","userArn","arn:aws:sts::123456789012:assumed-role/acq-sim-test-console-api/synthetic"));
    var event=Map.of("requestContext",rc,"path",path,"resource","/{proxy+}","pathParameters",Map.of("proxy",path.substring(1)),"httpMethod","POST","body",text,"isBase64Encoded",false,"headers",Map.of("Content-Type","application/json",TestMandates.HEADER,b.mandateRef()));
    var rest=new TestRest(false,grants,"abcdefghij",TestPurchase::authorize,Clock.systemUTC(),"acl.test.invalid","");
    var out=new ByteArrayOutputStream();
    try(var client=mockStatic(TestAclTransport.class)) {
      client.when(()->TestAclTransport.response(any(),anyInt(),any())).thenCallRealMethod();
      var transport=mock(TestAclTransport.class);var http=mock(java.net.http.HttpClient.class);
      client.when(()->TestAclTransport.from(any(),any(),any(),eq(true))).thenReturn(transport);
      when(transport.acl()).thenReturn(http);
      when(transport.post(any(),any())).thenReturn(mock(java.net.http.HttpRequest.class));
      when(http.send(any(),any())).thenThrow(new IOException("lost"));
      rest.handle(new ByteArrayInputStream(WireJson.write(event).getBytes()),out,null);
      var response=WireJson.tree(out.toString());
      var tree=WireJson.tree(response.get("body").asText());
      String actual=response.get("statusCode").asText()+":"+tree.path("outcome").asText()+":"+tree.path("disposition").asText()+":"+tree.path("error").asText();
      assertEquals(13,tree.size());
      var forwarded=TestAclTransport.response(ref,response.path("statusCode").asInt(),response.path("body").asText().getBytes());
      assertEquals(response.path("body").asText(),new String(forwarded.body()));
      if(mode.equals("lostReply")) {
        assertFalse(tree.path("authorizationId").isNull());
        assertEquals(P,tree.path("transactionId").asText());
        assertEquals(2,tree.path("businessVersion").asInt());
        verify(http,times(1)).send(any(),any());
        verify(claims.constructed().getFirst(),times(1)).claim(any(),any(),any());
        verify(dispatch.constructed().getFirst(),times(1)).dispatchIntent(any(),any(),any());
      } else verifyNoInteractions(db,claims.constructed().getFirst(),dispatch.constructed().getFirst(),http);
      if (Set.of("restart","conflict","badLink","risk","new","rollover","changed").contains(mode)) {
        assertTrue(tree.path("authorizationId").isNull());
        assertTrue(tree.path("originalCorrelationId").isNull());
      } else if (!mode.equals("lostReply")) {
        assertEquals(R,tree.path("authorizationId").asText());
        assertEquals(C,tree.path("originalCorrelationId").asText());
        assertEquals(ver,tree.path("businessVersion").asLong());
      }
      assertEquals(expected,actual);
    }
  }
 }
}
