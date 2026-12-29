# Offline migration check: emit counts only. Compare bindings before refresh.
def valid:
  .version==4 and (.lineage|type=="string" and test("^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")) and
  (.serial|type=="number" and .>=0 and floor==.) and
  (.resources|type=="array" and all(.[];
    (.mode|IN("managed","data")) and (.instances|type=="array" and
      all(.[];.status==null and .deposed==null and (.attributes|type=="object")))));
def bindings:
  [.resources[]|select(.mode=="managed") as $r | $r.instances[] |
   {address:([$r.module,$r.type,$r.name]|map(select(.!=null))|join(".")),
    key:.index_key,provider:$r.provider,attributes:.attributes,private:.private,
    schema_version:.schema_version,sensitive_attributes:(.sensitive_attributes//[])}] | sort_by(.address,.key);
def unique_bindings: length==(unique_by(.address,.key)|length);
def owned($owners): all(.[]; .address as $a | ($owners|index($a))!=null);
select(length==4 and all(.[];valid)) |
select(.[0].lineage==.[1].lineage and .[0].serial<=.[1].serial and
  ([.[0],.[2],.[3]]|map(.lineage)|unique|length)==3) |
select(($f|length)==1 and ($a|length)==1) |
$f[0].foundation as $foundation | $a[0].application as $application |
select(($foundation+$application|unique|length)==(($foundation|length)+($application|length))) |
map(bindings) as [$source,$left,$infra,$app] |
select(($source|unique_bindings) and $left==[] and
       ($infra|owned($foundation)) and ($app|owned($application)) and
       $source==(($infra+$app)|sort_by(.address,.key))) |
{original:($source|length),foundation:($infra|length),application:($app|length),remaining:0}
