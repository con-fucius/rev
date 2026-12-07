"use strict";
const {test} = require("node:test"), assert = require("node:assert/strict"), fs = require("node:fs"), vm = require("node:vm");
const source = fs.readFileSync(`${__dirname}/../static/admin.js`, "utf8");
const start = source.indexOf("function supportingPackage("), end = source.indexOf("async function load()", start);
const convert = vm.runInNewContext(source.slice(start,end) + ";supportingPackage", {TextDecoder,TextEncoder,Error});
const packageText = JSON.stringify({context:{table:{name:"approved"}},reference_cases:{cases:[]},supporting_text:"Existing guidance"});
const bytes = text => new TextEncoder().encode(text);

test("Markdown/TXT replaces only supporting text and does not mutate the draft", () => {
  for (const name of ["guidance.md","guidance.TXT"]) {
    const material = "# Guidance\r\n\tRevenue: é, 水.\n<script>text only</script>";
    const result = JSON.parse(convert(packageText,name,bytes(material)));
    assert.equal(result.supporting_text,material);
    assert.deepEqual(result.context,JSON.parse(packageText).context);
    assert.deepEqual(result.reference_cases,JSON.parse(packageText).reference_cases);
    assert.equal(JSON.parse(packageText).supporting_text,"Existing guidance");
  }
});
test("UTF-8 BOM accepted and Unicode characters counted rather than UTF-16 units", () => {
  assert.equal(JSON.parse(convert(packageText,"a.md",bytes("\ufeffGuidance"))).supporting_text,"Guidance");
  assert.equal([...JSON.parse(convert(packageText,"a.md",bytes("📄".repeat(6000)))).supporting_text].length,6000);
  assert.equal(JSON.parse(convert(packageText,"a.txt",bytes("x".repeat(12000)))).supporting_text.length,12000);
});
test("Unsupported extensions, malformed encodings, binary controls and blank input fail", () => {
  for (const name of ["a.docx","a.doc","a.md.exe","a.txt\n","a"])
    assert.throws(() => convert(packageText,name,bytes("Guidance")),/Choose a Markdown/);
  for (const value of [new Uint8Array([0xc3,0x28]),new Uint8Array([0xff,0xfe,65,0])])
    assert.throws(() => convert(packageText,"a.txt",value),/UTF-8/);
  for (const text of [""," \r\n\t","PK\u0003\u0004","hello\u0000","hello\u007f"])
    assert.throws(() => convert(packageText,"a.md",bytes(text)),/non-empty text/);
});
test("Character, file-byte and complete-package bounds reject without truncation", () => {
  assert.throws(() => convert(packageText,"a.txt",bytes("x".repeat(12001))),/12,000/);
  assert.throws(() => convert(packageText,"a.txt",new Uint8Array(32001)),/file exceeds 32 KB/);
  const draft=JSON.stringify({...JSON.parse(packageText),context:{note:"x".repeat(31000)}});
  assert.throws(() => convert(draft,"a.md",bytes("y".repeat(2000))),/complete package/);
  assert.throws(() => convert(packageText,"a.txt",bytes("📄".repeat(8000))),/complete package/);
});
test("Invalid editor JSON or missing package fields retain the existing draft", () => {
  for (const draft of ["{broken","null","[]","{}",'{"supporting_text":0}'])
    assert.throws(() => convert(draft,"a.md",bytes("Guidance")));
});
