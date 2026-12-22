"""OF-022 offline decision queue prototype: the page's own scripts, run on invented records."""
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

PAGE = (Path(__file__).resolve().parents[1] / "docs" / "watcher-decision-queue.html").read_text()
SCRIPTS = dict(re.findall(r'<script id="(\w+)">(.*?)</script>', PAGE, re.S))


def node():
    """A Node 15 or newer on this machine, or None."""
    found = [shutil.which("node"), *map(str, sorted(Path.home().glob(".nvm/versions/node/v*/bin/node"), reverse=True))]
    for n in filter(None, found):
        r = subprocess.run([n, "--version"], capture_output=True, text=True)
        if not r.returncode and int(r.stdout.lstrip("v").split(".")[0]) >= 15:
            return n
    return None


NODE = node()

SETUP = r"""
const assert = require("assert");
const NOW = Date.parse("2030-01-01T12:00:00Z");
const base = () => fixtures(NOW).owner.snapshot.records[0];
const snap = (records, extra) => Object.assign(fixtures(NOW).empty.snapshot, {records}, extra);
const rec = extra => Object.assign(base(), extra);
const run = (records, extra, now) => DecisionQueue.project(snap(records, extra), now === undefined ? NOW : now);
const ids = list => list.map(x => x.id);
const counts = q => [q.needs.length, q.activity.length, q.history.length, q.blocked];
"""


@unittest.skipUnless(NODE, "Node 15 or newer not found: page tests not run")
class DecisionQueuePage(unittest.TestCase):
    def js(self, body, before="", after=""):
        source = "\n".join([before, SCRIPTS["projection"], SCRIPTS["fixtures"], after, SETUP, body])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "case.js"
            path.write_text(source)
            r = subprocess.run([NODE, str(path)], cwd=tmp, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_fixture_scenarios(self):
        self.js(r"""
const expected = {owner:[1,0,0,0], routine:[0,2,0,0], expired:[0,1,0,1], expiring:[2,0,0,0], declined:[0,0,1,0],
  covered:[0,1,1,1], mismatch:[0,1,0,1], conflict:[0,1,0,1], empty:[0,0,0,0]};
const all = fixtures(NOW);
for (const [name, want] of Object.entries(expected)) {
  const q = DecisionQueue.project(all[name].snapshot, NOW);
  assert.strictEqual(q.available, true, name);
  assert.deepStrictEqual(counts(q), want, name);
}
for (const name of ["stale", "missing", "invalid"]) {
  const q = DecisionQueue.project(all[name].snapshot, NOW);
  assert.strictEqual(q.available, false, name);
  assert.ok(q.reason, name);
  assert.deepStrictEqual(counts(q), [0,0,0,0], name);
}
""")

    def test_snapshot_validation_and_age(self):
        self.js(r"""
const bad = [{fictional:false}, {fictional:"true"}, {schema:"other"}, {version:2}, {generatedAt:"2030-01-01T12:00:00"},
  {generatedAt:"2030-02-30T12:00:00Z"}, {generatedAt:"2030-01-01T12:00:01Z"}, {handoff:""}, {environment:null},
  {records:{}}, {currentRevisions:null}, {currentRevisions:[{action:"deploy"}]}];
for (const extra of bad) assert.strictEqual(run([base()], extra).available, false, JSON.stringify(extra));
assert.strictEqual(DecisionQueue.project([], NOW).available, false);
const limit = DecisionQueue.MAX_AGE_MS;
assert.strictEqual(run([base()], {}, NOW + limit - 1).available, true);
assert.strictEqual(run([base()], {}, NOW + limit).available, false);
assert.strictEqual(run([], {generatedAt:"2030-01-01T07:00:00-05:00"}).available, true);
""")

    def test_eligibility_blocks(self):
        self.js(r"""
const sha = base().revision, review = base().review;
const bad = [{reason:""}, {evidence:{summary:"x"}}, {expiresAt:"soon"}, {coverage:"unknown"}, {coverage:undefined},
  {handoff:"OLD"}, {environment:"elsewhere"}, {revision:"abc"}, {revision:"3".repeat(40)}, {target:"Sample Board"},
  {action:"Deploy"}, {action:"mystery"}, {action:"constructor"}, {status:"maybe"}, {id:""}, {review:undefined},
  {review:{...review, reviewer:" sample builder "}}, {review:{...review, kind:"plan-review"}},
  {review:{...review, verdict:"failed"}}, {review:{...review, revision:"2".repeat(40)}}];
for (const extra of bad) assert.deepStrictEqual(counts(run([rec(extra)])), [0,1,0,1], JSON.stringify(extra));
assert.deepStrictEqual(counts(run([null, 7])), [0,2,0,2]);
assert.deepStrictEqual(counts(run([base()], {currentRevisions:[]})), [0,1,0,1]);
const two = [sha, "3".repeat(40)].map(revision => ({action:"deploy", target:"sample-board", revision}));
assert.deepStrictEqual(counts(run([base()], {currentRevisions:two})), [0,1,0,1]);
// a bad record does not take a good one down with it
assert.deepStrictEqual(counts(run([base(), rec({id:"Z", target:"other", reason:""})])), [1,1,0,1]);
""")

    def test_every_reserved_category_needs_its_review(self):
        self.js(r"""
const forms = {"commit-review":"a".repeat(40), "version-review":"1.2.3"};
const actions = Object.keys(DecisionQueue.RESERVED);
assert.strictEqual(actions.length, 10);
for (const action of actions) {
  const kind = DecisionQueue.RESERVED[action].review, revision = forms[kind] || "request-9";
  const review = {kind, reviewer:"R", author:"A", revision, verdict:"passed"};
  const extra = {currentRevisions:[{action, target:"sample-board", revision}]};
  assert.strictEqual(run([rec({action, revision, review})], extra).needs.length, 1, action);
  assert.strictEqual(run([rec({action, revision, review:null})], extra).needs.length, 0, action);
}
""")

    def test_precedence_duplicates_and_new_revisions(self):
        self.js(r"""
const a = rec({id:"A"}), b = rec({id:"B"});
assert.deepStrictEqual(ids(run([b, a, a]).needs), ["A"]);
assert.deepStrictEqual(counts(run([a, a])), [1,0,0,0]);
// lowest eligible ID wins, and the ineligible copy does not show up elsewhere
let q = run([rec({id:"A", reason:""}), b]);
assert.deepStrictEqual([ids(q.needs), counts(q)], [["B"], [1,0,0,0]]);
assert.deepStrictEqual(counts(run([a, rec({id:"B", coverage:"covered"})])), [0,1,0,1]);
for (const status of ["approved", "declined", "covered", "superseded"]) {
  q = run([a, rec({id:"T", status, handoff:"OLD", expiresAt:"2000-01-01T00:00:00Z"})]);
  assert.deepStrictEqual([ids(q.history), counts(q)], [["T"], [0,0,1,0]], status);
}
// conflicting content under one ID: one explanation, in either order
const other = rec({id:"A", status:"approved"});
for (const records of [[a, other], [other, a]]) assert.deepStrictEqual(counts(run(records)), [0,1,0,1]);
q = run([a, other, b]);
assert.deepStrictEqual([ids(q.activity), q.needs.length], [["A", "B"], 0]);
// an old decision does not hide a genuinely new current revision
const old = rec({id:"OLD", revision:"2".repeat(40), status:"declined"});
assert.deepStrictEqual(counts(run([old, a])), [1,0,1,0]);
""")

    def test_exact_expiry_and_exclusivity(self):
        self.js(r"""
const soon = rec({id:"SOON", expiresAt:"2030-01-01T12:00:10Z"});
const later = rec({id:"LATER", target:"other-board", expiresAt:"2030-01-01T07:05:00-05:00"});
const extra = {currentRevisions:["sample-board", "other-board"].map(target => ({action:"deploy", target, revision:base().revision}))};
const at = ms => run([soon, later], extra, NOW + ms);
assert.deepStrictEqual(ids(at(9999).needs), ["SOON", "LATER"]);
const q = at(10000);
assert.deepStrictEqual([ids(q.needs), ids(q.activity), q.blocked], [["LATER"], ["SOON"], 1]);
assert.match(q.activity[0].reason, /^Expired/);
for (const [name, f] of Object.entries(fixtures(NOW))) {
  const v = DecisionQueue.project(f.snapshot, NOW);
  const shown = [...ids(v.needs), ...ids(v.activity), ...ids(v.history)];
  assert.strictEqual(new Set(shown).size, shown.length, name);
}
""")

    def test_page_updates_while_open(self):
        fake = r"""
let clock = Date.parse("2030-01-01T12:00:00Z"), tick, visible;
Date.now = () => clock;
const make = () => ({textContent:"", hidden:false, children:[], value:"",
  append(...x) { this.children.push(...x); }, replaceChildren(...x) { this.children = x; },
  addEventListener(type, f) { this["on" + type] = f; }});
const els = {};
globalThis.document = {createElement: make, getElementById: i => els[i] || (els[i] = make()),
  addEventListener(type, f) { visible = f; }};
globalThis.setInterval = f => { tick = f; };
"""
        self.js(r"""
const words = e => [e.textContent, ...e.children.map(words)].join(" ");
const choose = name => { els.scenario.value = name; els.scenario.onchange(); };
assert.strictEqual(els.count.textContent, "1");
choose("expiring");
assert.strictEqual(els.count.textContent, "2");
const quiet = els.needslist.children[0];
clock += 29000; tick();
assert.strictEqual(els.needslist.children[0], quiet);
clock += 1000; tick();
assert.strictEqual(els.count.textContent, "1");
assert.strictEqual(els.needslist.children.length, 1);
assert.match(els.blocked.textContent, /^1 blocked/);
assert.match(words(els.actlist), /Expired at/);
clock += DecisionQueue.MAX_AGE_MS; visible();
assert.strictEqual(els.count.textContent, "Unavailable");
assert.deepStrictEqual([els.needslist.children.length, els.actlist.children.length, els.histlist.children.length], [0,0,0]);
assert.deepStrictEqual([els.activity.hidden, els.history.hidden, els.blocked.textContent], [true, true, ""]);
assert.match(els.status.textContent, /stale/);
choose("empty");
assert.deepStrictEqual([els.count.textContent, els.activity.hidden], ["0", false]);
choose("missing");
assert.strictEqual(els.count.textContent, "Unavailable");
""", before=fake, after=SCRIPTS["view"])


class DecisionQueueStatic(unittest.TestCase):
    def test_label_and_no_unsafe_sinks_network_or_links(self):
        self.assertIn("Offline prototype • fictional records", PAGE)
        self.assertIn("default-src 'none'", PAGE)
        for banned in (r"innerHTML", r"outerHTML", r"insertAdjacentHTML", r"document\.write", r"\beval\b", r"Function\(",
                       r"\bfetch\s*\(", r"XMLHttpRequest", r"WebSocket", r"EventSource", r"sendBeacon", r"\bimport\s*\(",
                       r"https?:", r"\bhref\b", r"\bsrc\s*=", r"<a[\s>]", r"<form", r"<button", r"url\(", r"@import",
                       r"localStorage", r"window\.open", r"location\b\s*[.=]"):
            self.assertIsNone(re.search(banned, PAGE), banned)


if __name__ == "__main__":
    unittest.main()
