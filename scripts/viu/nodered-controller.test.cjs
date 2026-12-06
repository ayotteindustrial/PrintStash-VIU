const assert = require("node:assert/strict");
const fs = require("node:fs");
const { test } = require("node:test");
const flows = JSON.parse(fs.readFileSync(__dirname+"/nodered-flows.json","utf8"));
const code = flows.find(n=>n.id==="viu-controller").func;
function harness() {
    let now=1000000,state,uid=0;
    const context={get:()=>state,set:(_,v)=>{state=v;}};
    class FakeDate extends Date {static now(){return now;}}
    const globals={get:()=>({randomUUID:()=>"mock-uuid-"+String(++uid).padStart(24,"0")})};
    const env={get:k=>k==="VIU_LED_COUNT_1"?"10":undefined};
    const run=new Function("msg","context","Date","global","env",code);
    const send=msg=>run(msg,context,FakeDate,globals,env);
    const ack=(request, extra={})=>send({topic:"report_result",bay:request.bay,
        controller_epoch:request.controller_epoch,sequence:request.sequence,ok:true,
        payload:{enabled:true,controller_online:true,print_enabled:false,...extra}});
    return {send,ack,advance:ms=>{now+=ms;},state:()=>state};
}
const status=(active=true,seq=0,events=[],state="ready",progress=0,interlock={})=>({
    topic:"status",payload:{epoch:"server-epoch",sequence:seq,events,
        session:{active,user_id:active?42:null,expires_at:active?2000:null},
        printers:[{id:1,status:state,snapshot_present:true,print_progress:progress,
            interlock:{enabled:true,print_enabled:false,...interlock}}]}});
const door=open=>({topic:"door",bay:1,payload:open});
const button=pressed=>({topic:"button",bay:1,payload:pressed});
const tick={topic:"tick"};
function baseline(h) {
    h.send(door(false));
    const out=h.send(status());
    h.ack(out[5][0]);
}
function grant(h) {
    const out=h.send(button(true));
    const request=out[5][0];
    assert.equal(request.payload.unlock_requested,true);
    assert.equal(h.state().bays[1].lock,false);
    h.ack(request,{unlock_allowed:true,unlock_id:request.payload.access_id});
    assert.equal(h.state().bays[1].lock,true);
    return request.payload.access_id;
}
test("unlock acknowledgement precedes energization; cycle ID persists on closure",()=>{
    const h=harness();baseline(h);const cycle=grant(h);
    const open=h.send(door(true))[5][0];assert.equal(open.payload.access_id,cycle);
    h.ack(open);
    const close=h.send(door(false));assert.equal(close[0][0].payload,false);
    assert.equal(close[5][0].payload.access_id,cycle);
    assert.equal(close[5][0].payload.door_open,false);
    h.ack(close[5][0],{print_enabled:true});
    h.send(status(true,0,[],"ready",0,{print_enabled:true}));
    assert.equal(h.state().bays[1].led,true);
});
test("unlock expires at ten seconds even with door open",()=>{
    const h=harness();baseline(h);grant(h);h.ack(h.send(door(true))[5][0]);
    for(let i=0;i<10;i++){
        h.advance(1000);
        const out=h.send(status());
        for(const r of out[5]||[]) h.ack(r);
    }
    assert.equal(h.state().bays[1].lock,false);
});
test("unauthorized opening emits security hook once",()=>{
    const h=harness();baseline(h);
    const first=h.send(door(true));
    assert.equal(first[6].length,1);
    assert.equal(h.send(door(true))[6],null);
    assert.equal(h.state().alarm,true);
});
test("open warning can be acknowledged; timeout overrides acknowledgement",()=>{
    const h=harness();baseline(h);grant(h);h.ack(h.send(door(true))[5][0]);
    h.advance(60000);h.send(status());h.send(tick);
    assert.equal(h.state().bays[1].buzzer,undefined);
    assert.equal(h.state().buzzer,true);
    h.send(button(false));h.send(button(true));assert.equal(h.state().bays[1].acknowledged,true);
    assert.equal(h.state().buzzer,false);
    h.send(status(false,1,[{seq:1,kind:"session_end",reason:"timeout"}]));
    assert.equal(h.state().bays[1].timeoutWarning,true);
    h.send(door(false));assert.equal(h.state().bays[1].timeoutWarning,false);
});
test("failed or stale report never unlocks",()=>{
    const h=harness();baseline(h);
    const out=h.send(button(true));const r=out[5][0];
    h.advance(3000);h.send(tick);h.ack(r,{unlock_allowed:true,unlock_id:r.payload.access_id});
    assert.equal(h.state().bays[1].lock,false);
});
test("start pending blocks unlock",()=>{
    const h=harness();baseline(h);h.send(status(true,0,[],"ready",0,{start_pending:true}));
    assert.equal(h.send(button(true))[5],null);
    assert.equal(h.state().bays[1].lock,false);
});
test("progress strip lights proportional blue pixels",()=>{
    const h=harness();h.send(door(false));
    const strip=h.send(status(true,0,[],"printing",0.4))[4].find(x=>x.bay===1);
    assert.equal(strip.led_count,10);assert.equal(strip.led_filled,4);
    assert.deepEqual(strip.payload.slice(0,4),Array.from({length:4},()=>[0,0,255]));
    assert.deepEqual(strip.payload[4],[0,0,0]);
});
test("authentication beeps are not replayed on startup",()=>{
    const h=harness();h.send(status(true,1,[{seq:1,kind:"auth_success"}]));
    assert.equal(h.state().beeps.length,0);
    h.send(status(true,2,[{seq:2,kind:"auth_success"}]));
    assert.deepEqual(h.state().beeps,[1]);
    h.send(status(true,3,[{seq:3,kind:"auth_failure"}]));
    assert.deepEqual(h.state().beeps,[1,3]);
});
