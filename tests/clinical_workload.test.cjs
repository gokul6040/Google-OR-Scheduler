const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync("web/app.js", "utf8");
const render = vm.runInNewContext(source.slice(
  source.indexOf("function teamWorkload("), source.indexOf("function renderTeamView(")
) + "\nteamWorkload");

test("weekly workload shows counts, rounded utilisation and zero capacity", () => {
  const full = render({ appointments: 52, capacity: 60 });
  assert.match(full, /52 \/ 60/);
  assert.match(full, />87%</);
  assert.match(render({ appointments: 44, capacity: 49 }), />90%</);
  assert.match(render({ appointments: 0, capacity: 0 }), /<strong>—<\/strong>/);
});

test("approved extra sessions stay visible even when the bar is full", () => {
  const result = render({ appointments: 53, capacity: 29, outsideWorkHours: 26 });
  assert.match(result, />183%</);
  assert.match(result, /width:100%/);
  assert.match(result, /26 outside working hours/);
});
