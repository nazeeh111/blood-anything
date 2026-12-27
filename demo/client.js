const byId = id => document.getElementById(id);
const text = (id, v) => { byId(id).textContent = v; };
const mode = {fixed:false, single:false, view:"outputs", index:dataset.first};
const hex = v => v.toString(16).padStart(2,"0").toUpperCase();
const parseModule = b64 => Uint8Array.from(atob(b64), ch => ch.charCodeAt(0));
const api = {};
let last;

function current() {
  return mode.single ? dataset.reduced : dataset.full;
}

function inspect() {
  const {width, outputs, mismatches} = last;
  const i = mode.index;
  text("coord", "x " + i%width + " · y " + Math.floor(i/width));
  byId("pixel").value = i;
  const rows = ["Red","Green","Blue","Alpha"].map((name,c) => {
    const a = outputs[0][4*i+c], b = outputs[1][4*i+c];
    return '<tr><th scope="row">'+name+'</th><td>'+a+'</td><td class="'+(a===b?"":"changed")+'">'+b+'</td></tr>';
  });
  byId("channels").innerHTML = rows.join("");
  const first = mismatches[0];
  text("finding", first === undefined ? "Every output byte matches this input" :
    "First mismatch at output[" + first + "] · " + outputs[0][first] + " → " + outputs[1][first]);
}

function render() {
  const {rows} = current();
  const width = rows[0].length, height = rows.length;
  const length = width*height*4;
  const inputs = [0,1].map(k => {
    const buffer = new DataView(new ArrayBuffer(length));
    rows.flat().forEach((pixel,i) => buffer.setUint32(4*i, pixel[k]));
    return new Uint8Array(buffer.buffer);
  });
  const outputs = [new Uint8Array(length), new Uint8Array(length)];
  const a = reference(...inputs, outputs[0], width, height);
  const b = api[mode.fixed?"fixed":"broken"](...inputs, outputs[1], width, height);
  const mismatches = [];
  for (let i=0;i<length;i++) if (outputs[0][i] !== outputs[1][i]) mismatches.push(i);
  last = {outputs,width,height,mismatches};
  const same = a === b && mismatches.length === 0;
  const full = !mode.single;
  const inputView = mode.view === "inputs";
  const bytes = mode.view === "bytes";
  text("headline", same ? "Count and image agree" : a === b ? "Same count. Wrong image." : "The counts disagree");
  text("summary", (a===b ? "Both implementations report " + a + (a===1 ? " changed pixel" : " changed pixels") : "Original " + a + ", port " + b) +
    ". " + (same ? "The repair matches all " + length + " output bytes." : mismatches.length + " of " + length + " output bytes disagree."));
  text("size", width + " × " + height + " px · RGBA8");
  text("counts", a + (a === b ? " = " : " ≠ ") + b);
  text("diff", mismatches.length + " / " + length);
  byId("switch").querySelector("span").textContent = mode.fixed?"Undo fix":"Apply fix";
  byId("shrink").querySelector("span").textContent = mode.single?"Full image":"Isolate one pixel";
  byId("pixel").max = width*height-1;
  byId("pixel").disabled = !full;
  for (const button of document.querySelectorAll("[data-view]"))
    button.setAttribute("aria-pressed", String(mode.view === button.dataset.view));
  for (const [i,id] of ["left","right"].entries()) {
    const canvas = byId(id), stage = canvas.parentElement, pre = stage.querySelector("pre");
    const pixels = inputView ? inputs[i] : outputs[i];
    text("name"+i, inputView ? ["Before","After"][i] : ["JavaScript","Blood · Wasm"][i]);
    text("stat"+i, inputView ? width + " × " + height : i ? (mode.fixed?"Repaired":"Channel swap") : "Pixelmatch 8.0");
    canvas.hidden = bytes;
    pre.hidden = !bytes;
    canvas.classList.toggle("single", mode.single);
    canvas.width=width;
    canvas.height=height;
    canvas.setAttribute("aria-label", (inputView ? ["Source A","Source B"][i] :
      (i?"Blood":"JavaScript") + " diff in " + (i && !mode.fixed?"blue":"red")) +
      ", " + width + " by " + height + " pixels");
    const ctx = canvas.getContext("2d");
    ctx.putImageData(new ImageData(new Uint8ClampedArray(pixels),width,height),0,0);
    if (bytes) {
      const lines = [];
      for (let p=0;p<length;p+=4) lines.push(String(p).padStart(3,"0")+"   "+Array.from(pixels.subarray(p,p+4),hex).join(" "));
      pre.textContent = lines.join("\n");
      pre.tabIndex = 0;
    }
  }
  inspect();
}

function safeRender() {
  try { render(); }
  catch(error) { blocked(error); }
}
function blocked(error) {
  text("headline","Replay stopped");
  text("summary", "The WebAssembly comparison failed. " + error.message);
  for (const button of document.querySelectorAll("button:not(#reset)")) button.disabled=true;
}
byId("switch").onclick=()=>{mode.fixed=!mode.fixed;safeRender();};
byId("shrink").onclick=()=>{mode.single=!mode.single;mode.index=mode.single?0:dataset.first;safeRender();};
byId("reset").onclick=()=>location.reload();
for (const button of document.querySelectorAll("[data-view]"))
  button.onclick=()=>{mode.view=button.dataset.view;safeRender();};
byId("pixel").oninput=event=>{mode.index=Number(event.target.value);inspect();};
for (const canvas of document.querySelectorAll("canvas")) {
  const locate = event => {
    const {width,height} = last;
    const r = canvas.getBoundingClientRect();
    const x = Math.max(0,Math.min(width-1,Math.floor((event.clientX-r.left)*width/r.width)));
    const y = Math.max(0,Math.min(height-1,Math.floor((event.clientY-r.top)*height/r.height)));
    mode.index = y*width+x;
    inspect();
  };
  canvas.onpointermove=locate;
  canvas.onclick=locate;
}
byId("save").onclick=()=>{
  const url=URL.createObjectURL(new Blob([JSON.stringify(current())+"\n"],{type:"application/x-ndjson"}));
  const link=document.createElement("a");
  link.href=url;link.download=mode.single?"pixelmatch-minimal.jsonl":"pixelmatch.jsonl";
  link.click();
  setTimeout(()=>URL.revokeObjectURL(url),5000);
};
byId("copy").onclick=async()=>{
  try {await navigator.clipboard.writeText(byId("command").textContent);text("copyStatus","Copied to clipboard");}
  catch {
    const range=document.createRange();range.selectNodeContents(byId("command"));
    getSelection().removeAllRanges();getSelection().addRange(range);
    text("copyStatus","Command selected. Use your keyboard to copy.");
  }
};
try {
  for (const name of ["broken","fixed"]) api[name]=pixelmatch(instantiate(dataset.abi,parseModule(dataset[name])));
  text("reducer", "The CLI reduced this " + dataset.before.toLocaleString("en-US") +
    "-byte input to " + dataset.after + " bytes in " + dataset.probes +
    " probes. The one-pixel case still catches the same mistake.");
  render();
} catch(error) { blocked(error); }
