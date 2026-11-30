import {afterEach,expect,test,vi} from "vitest";
const files=vi.hoisted(()=>({lstatSync:vi.fn(),readFileSync:vi.fn()}));
vi.mock("node:fs",()=>files);
import * as fs from "node:fs";
import {continuousDeadline} from "../src/continuous-deadline.js";

afterEach(()=>vi.restoreAllMocks());
const env={MICROSTRUCTURE_CONTINUOUS:"1",MICROSTRUCTURE_MANAGED_LINUX:"1",MICROSTRUCTURE_ROLE:"COLLECTOR",
  MICROSTRUCTURE_CAMPAIGN_SHA:"a".repeat(64),MICROSTRUCTURE_CAMPAIGN_INVOCATION:"b".repeat(32),MICROSTRUCTURE_FINALIZATION_SECONDS:"3600"};
function fixture(){
  let tick=0;
  const value:any={version:1,boot_id:"boot",config_sha256:"a".repeat(64),invocation_id:"b".repeat(32),
    issued_monotonic:100,stop_monotonic:10000,expires_monotonic:10300,generation:1};
  vi.spyOn(process.hrtime,"bigint").mockReturnValue(200_000_000_000n);
  vi.spyOn(Date,"now").mockReturnValue(1000000);
  vi.spyOn(performance,"now").mockImplementation(()=>tick);
  vi.spyOn(fs,"lstatSync").mockReturnValue({uid:0,mode:0o100644,isSymbolicLink:()=>false} as any);
  vi.spyOn(fs,"readFileSync").mockImplementation(((file:string)=>file.includes("boot_id")?"boot":JSON.stringify(value)) as any);
  return {value,advance:()=>{tick+=1001;}};
}
test("root lease renews cutoff without process restart and rejects generation rollback",()=>{
  const f=fixture(),deadline=continuousDeadline(env)!;
  expect(deadline()).toBe(7050000);
  f.value.expires_monotonic+=86400;f.value.stop_monotonic+=86400;f.value.generation++;
  f.advance();expect(deadline()).toBe(93450000);
  f.value.generation=1;f.advance();expect(()=>deadline()).toThrow("INVALID_OR_EXPIRED");
});
test.each(["boot","owner","ttl","trust"])("invalid %s lease never grants continuous capture",kind=>{
  const f=fixture();
  if(kind==="boot")f.value.boot_id="old-boot";
  if(kind==="owner")f.value.invocation_id="c".repeat(32);
  if(kind==="ttl")f.value.expires_monotonic+=8*86400;
  if(kind==="trust")vi.mocked(fs.lstatSync).mockReturnValue({uid:1000,mode:0o100644,isSymbolicLink:()=>false} as any);
  expect(()=>continuousDeadline(env)!()).toThrow();
});
