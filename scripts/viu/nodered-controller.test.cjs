const assert = require("node:assert/strict");
const fs = require("node:fs");
const { test } = require("node:test");
const flows = JSON.parse(fs.readFileSync(__dirname + "/nodered-flows.json","utf8"));
const code = flows.find(n => n.id === "viu-controller").func;
function harness() {
    let now = 1000000, state;
    const context = {get: () => state, set: (_,value) => {state=value;}};
    class FakeDate extends Date { static now() { return now; } }
    const run = new Function("msg","context","Date",code);
    return {send: msg => run(msg,context,FakeDate), advance: ms => {now += ms;}, state: () => state};
}
const status = (active, sequence=0, events=[], printerStatus="ready") => ({
    topic:"status", payload:{epoch:"one",sequence,events,
        session:{active,user_id:active ? 42 : null,expires_at:active ? 1200 : null},
        printers:[{id:1,status:printerStatus,snapshot_present:true}]}
});
test("authorized button, door and expiry", () => {
    const h=harness();
    h.send({topic:"door",bay:1,payload:false});
    h.send(status(true));
    const unlock=h.send({topic:"button",bay:1,payload:true});
    assert.equal(unlock[0][0].payload,true);
    h.send({topic:"door",bay:1,payload:true});
    h.send(status(false,1,[{seq:1,kind:"session_end",reason:"timeout"}]));
    assert.equal(h.state().bays[1].lock,false);
    assert.equal(h.state().bays[1].warning,true);
    h.send({topic:"door",bay:1,payload:false});
    assert.equal(h.state().bays[1].warning,false);
});
test("unauthorized opening latches alarm", () => {
    const h=harness();
    h.send({topic:"door",bay:1,payload:false});
    h.send({topic:"door",bay:1,payload:true});
    assert.equal(h.state().alarm,true);
    h.send({topic:"alarm_reset"});
    assert.equal(h.state().alarm,true);
});
test("printing and stale feed prevent unlock", () => {
    const h=harness();
    h.send({topic:"door",bay:1,payload:false});
    h.send(status(true,0,[],"printing"));
    h.send({topic:"button",bay:1,payload:true});
    assert.equal(h.state().bays[1].lock,false);
    h.send({topic:"button",bay:1,payload:false});
    h.send(status(true));
    h.advance(6000);
    h.send({topic:"button",bay:1,payload:true});
    assert.equal(h.state().bays[1].lock,false);
});
test("one and three beeps, no replay on startup", () => {
    const h=harness();
    h.send(status(false,1,[{seq:1,kind:"auth_success"}]));
    assert.equal(h.state().beepCount,0);
    h.send(status(true,2,[{seq:2,kind:"auth_success"}]));
    assert.equal(h.state().beepCount,1);
    h.send(status(true,3,[{seq:3,kind:"auth_failure"}]));
    assert.equal(h.state().beepCount,3);
});
