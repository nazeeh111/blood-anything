// Exercise the exact embedded modules without a DOM. The browser test covers the UI.
import { readFileSync } from "node:fs";
import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";

const html = readFileSync(process.argv[2] || fileURLToPath(new URL("../src/blood_anything/demo.html", import.meta.url)), "utf8");
const source = html.split('<script type="module">')[1].split("</script>")[0];
const prefix = source.slice(0,source.indexOf("const byId ="));
assert(!prefix.includes("import "), "demo should be offline");
const program = prefix + "\nexport {dataset, reference};";
const { dataset, reference, instantiate, pixelmatch } = await import("data:text/javascript;base64," + Buffer.from(program).toString("base64"));
const variants = ["broken","fixed"].map(name=>pixelmatch(instantiate(dataset.abi,Buffer.from(dataset[name],"base64"))));
for (const key of ["full","reduced"]) {
  const rows = dataset[key].rows;
  const w=rows[0].length, h=rows.length;
  const buffers=[0,1].map(i=>{
    const buffer = Buffer.alloc(4*w*h);
    rows.flat().forEach((pair,n)=>buffer.writeUInt32BE(pair[i],n*4));
    return buffer;
  });
  const comparisons=[reference,...variants].map(impl=>{
    const pixels=new Uint8Array(4*w*h);
    return {count:impl(...buffers,pixels,w,h), pixels};
  });
  assert.equal(comparisons[0].count,comparisons[1].count);
  assert.notDeepEqual(comparisons[0].pixels,comparisons[1].pixels);
  assert.deepEqual(comparisons[0],comparisons[2]);
  assert.equal(Buffer.byteLength(JSON.stringify(dataset[key])),key==="full"?dataset.before:dataset.after);
  const start=key==="full"?dataset.first*4:0;
  assert.equal(comparisons[0].pixels[start],255);
  assert.equal(comparisons[1].pixels[start],0);
  console.log(key,w,h,comparisons.map(x=>x.count),comparisons.map(x=>x.pixels.slice(start,start+4)));
}
