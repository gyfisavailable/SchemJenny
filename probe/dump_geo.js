const wires = await eda.sch_PrimitiveWire.getAll();
const comps = await eda.sch_PrimitiveComponent.getAll();
const real = comps.filter(c => c.componentType !== 'sheet');
const out = { wires: [], comps: [] };
for (const w of wires) {
  out.wires.push({ id: w.primitiveId, net: w.net, line: w.line });
}
for (const c of real) {
  let pins = [];
  try { pins = await eda.sch_PrimitiveComponent.getAllPinsByPrimitiveId(c.primitiveId); } catch(e) { pins = 'ERR:' + (e.message||e); }
  out.comps.push({ ref: c.name, id: c.primitiveId, x: c.x, y: c.y, rot: c.rotation, pins: pins });
}
return out;
